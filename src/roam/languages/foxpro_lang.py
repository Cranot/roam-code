"""Visual FoxPro language extractor (regex-only, no tree-sitter)."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import struct
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from .base import LanguageExtractor

log = logging.getLogger(__name__)


# -- Encoding detection ------------------------------------------------

# Windows codepages commonly used with VFP, ordered by global prevalence.
# VFP is a Windows-era tool; .prg files almost always use a Windows codepage
# matching the developer's locale (cp1252 Western, cp1251 Cyrillic, cp1253
# Greek, cp1254 Turkish, cp1250 Central European, cp932 Japanese, cp936
# Simplified Chinese, cp949 Korean, cp950 Traditional Chinese, etc.).
# Latin-1 (iso-8859-1) is the final fallback — it maps every byte 0x00-0xFF
# to a codepoint, so it never raises UnicodeDecodeError.
_FALLBACK_CODEPAGES = (
    "cp1252",
    "cp1251",
    "cp1250",
    "cp1253",
    "cp1254",
    "cp1255",
    "cp1256",
    "cp932",
    "cp936",
    "cp949",
    "cp950",
    "latin-1",
)


def _decode_source(source: bytes) -> str:
    """Decode VFP source bytes to str with smart encoding detection.

    Strategy (zero external dependencies):
    1. BOM detection (UTF-8-BOM, UTF-16 LE/BE)
    2. Strict UTF-8 (modern editors may have re-saved legacy files)
    3. Heuristic: try common Windows codepages — pick the first that
       decodes cleanly AND produces the most printable characters
    4. Latin-1 fallback (always succeeds)
    """
    if not source:
        return ""

    # 1. BOM detection
    if source[:3] == b"\xef\xbb\xbf":
        return source[3:].decode("utf-8", errors="replace")
    if source[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return source.decode("utf-16")

    # 2. Strict UTF-8
    try:
        return source.decode("utf-8")
    except UnicodeDecodeError:
        # Expected-signal probe, not a fallback failure: a UnicodeDecodeError
        # here just means the file is not UTF-8, so we cascade to the
        # codepage heuristic below. No lineage needed.
        pass

    # 3. Heuristic codepage selection — try each and score by printability
    best_text = None
    best_score = -1
    # Only sample up to 8 KB for speed on large files
    sample = source[:8192]
    for cp in _FALLBACK_CODEPAGES:
        try:
            text = sample.decode(cp)
        except (UnicodeDecodeError, LookupError):
            continue
        # Score: count of printable chars (letters, digits, whitespace, common punct)
        score = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
        if score > best_score:
            best_score = score
            best_text = cp

    if best_text and best_text != "latin-1":
        try:
            return source.decode(best_text)
        except UnicodeDecodeError:
            # Expected-signal probe: the codepage that scored best on an
            # 8 KB sample can still fail on the full file. Cascade to the
            # latin-1 total fallback below. No lineage needed.
            pass

    # 4. Latin-1 always works (every byte maps to a codepoint)
    return source.decode("latin-1")


# -- Preprocessing helpers ---------------------------------------------


_RE_LITERAL = re.compile(r"""'[^']*'|"[^"]*"|\[[^\]]*\]""")
_RE_LITERAL_OR_COMMENT = re.compile(_RE_LITERAL.pattern + r"|&&")
_RE_NOTE = re.compile(r"^NOTE(?:\s|$)", re.IGNORECASE)
_RE_TEXT = re.compile(r"^TEXT(?:\s+(?:TO|NOSHOW|TEXTMERGE|ADDITIVE|PRETEXT)\b|$)", re.IGNORECASE)
_RE_ENDTEXT = re.compile(r"^ENDT(?:EXT)?\b", re.IGNORECASE)


def _logical_lines(text: str) -> list[str]:
    """Keep the original line slots, anchoring a continued statement at its first line.

    Editor-disabled lines (*!*) are ordinary star comments. A trailing semicolon
    on a comment continues that comment, while one before && continues code.
    Treat TEXT payload as opaque, including dynamic TEXTMERGE expressions.
    """
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [""] * len(raw_lines)
    in_text = continuing_comment = False
    parts: list[str] = []
    start = 0
    for i, raw in enumerate(raw_lines):
        line = raw.strip()
        if in_text:
            in_text = not _RE_ENDTEXT.match(line)
            continue
        if continuing_comment or (not parts and (line.startswith("*") or _RE_NOTE.match(line))):
            continuing_comment = line.endswith(";")
            continue
        code = _strip_inline_comment(line)
        continuing_comment = len(code) < len(line) and line.endswith(";")
        if not code:
            continue
        if not parts:
            start = i
        if code.endswith(";") and i + 1 < len(raw_lines):
            parts.append(code[:-1].rstrip())
            continue
        if parts:
            code = " ".join([*parts, code]).strip()
            parts.clear()
        if _RE_TEXT.match(code):
            in_text = True
        else:
            lines[start] = code
    return lines


def _strip_inline_comment(line: str) -> str:
    """Remove && inline comment, respecting quoted strings."""
    if "&&" in line:
        for token in _RE_LITERAL_OR_COMMENT.finditer(line):
            if token[0] == "&&":
                return line[: token.start()].rstrip()
    return line


# -- Regex patterns ----------------------------------------------------

_RE_FUNC = re.compile(
    r"^\s*(FUNC(?:TION)?|PROC(?:EDURE)?)\s+(\w+(?:\.\w+)*)",
    re.IGNORECASE,
)
_RE_ENDFUNC = re.compile(
    r"^\s*(ENDFUNC(?:TION)?|ENDPROC(?:EDURE)?)\b",
    re.IGNORECASE,
)
_RE_CLASS = re.compile(
    r"^\s*DEFINE\s+CLASS\s+(\w+)\s+AS\s+(\w+)(?:\s+OF\s+(\S+))?",
    re.IGNORECASE,
)
_RE_ENDDEFINE = re.compile(
    r"^\s*ENDDEFINE\b",
    re.IGNORECASE,
)
_RE_DEFINE_CONST = re.compile(
    r"^\s*#DEFINE\s+(\w+)\s+(.*)",
    re.IGNORECASE,
)
_RE_PROPERTY = re.compile(
    r"^\s*(\w+)\s*=\s*(.+)",
)

# Reference patterns
_RE_DO_FILE = re.compile(
    r"^\s*DO\s+(\w+)(?:\s+WITH\b)?",
    re.IGNORECASE,
)
_FILE_OPERAND = rf"({_RE_LITERAL.pattern}|\S+)"
_RE_DO_IN = re.compile(r"^\s*DO\s+(\w+)\s+IN\s+" + _FILE_OPERAND, re.IGNORECASE)
_RE_SET_LIBRARY = re.compile(r"^\s*SET\s+(?:PROCEDURE|CLASSLIB)\s+TO\s+" + _FILE_OPERAND, re.IGNORECASE)
_RE_INCLUDE = re.compile(
    r'^\s*#INCLUDE\s+["\']?([^"\']+)',
    re.IGNORECASE,
)
_RE_CREATEOBJ = re.compile(
    r'\bCREATEOBJECT\s*\(\s*["\'](\w+)["\']',
    re.IGNORECASE,
)
_RE_NEWOBJ = re.compile(
    r'\bNEWOBJECT\s*\(\s*["\'](\w+)["\']\s*,\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_RE_DECLARE = re.compile(
    r"^\s*DECLARE\s+\w+\s+(\w+)\s+IN\s+(\S+)",
    re.IGNORECASE,
)

# Limit function calls to expression operands and standalone calls. A general
# search for name(...) also picks up SQL table names and column definitions.
_RE_EXPR_START = re.compile(r"^(?:=|[\w.]+\s*=|(?:RETURN|IF|CASE|DO\s+WHILE|SCAN\s+FOR)\b)", re.IGNORECASE)
_RE_DOTTED_LOGICAL = re.compile(r"\.(AND|OR|NOT)\.", re.IGNORECASE)
_RE_EXPR_CALL = re.compile(
    r"(?:^|(?<![\w.])(?:AND|OR)\b)\s*(?:(?:!|\(|NOT\b)\s*)*(?!NOT\b)([a-z_]\w*)\s*\(",
    re.IGNORECASE,
)
_RE_STANDALONE_CALL = re.compile(r"^([a-z_]\w*)\(", re.IGNORECASE)
_RE_ARRAY_DECLARATION = re.compile(
    r"^(?:LOCAL|PUBLIC|PRIVATE|DIMENSION|DECLARE|LPARAMETERS|PARAMETERS)\s+",
    re.IGNORECASE,
)
_RE_ARRAY_NAME = re.compile(r"\b(\w+)\s*[\[(]")


# DO FORM formname — opens a form (links .prg → .scx)
_RE_DO_FORM = re.compile(r"^\s*DO\s+FORM\s+" + _FILE_OPERAND, re.IGNORECASE)

# obj.method(args) — method call on an object (mid-line search)
# Matches THIS.method(), THISFORM.method(), var.method()
_RE_METHOD_CALL = re.compile(
    r"\b(\w+)\.(\w+)\s*\(",
)

# VFP built-in functions — comprehensive list from VFP9 language reference.
# Used to exclude built-in calls from reference extraction (reduces noise).
# Source: hackfox.github.io/section4/, vfphelp.com VFP9 docs
_VFP_BUILTINS = frozenset(
    {
        # -- Math --
        "ABS",
        "ACOS",
        "ASIN",
        "ATN2",
        "CEILING",
        "COS",
        "EXP",
        "FLOOR",
        "FV",
        "INT",
        "LOG",
        "LOG10",
        "MAX",
        "MIN",
        "MOD",
        "PI",
        "PV",
        "RAND",
        "ROUND",
        "SIGN",
        "SIN",
        "SQRT",
        "TAN",
        "VAL",
        # -- String --
        "ALLTRIM",
        "ASC",
        "AT",
        "ATC",
        "ATCC",
        "ATCLINE",
        "ATLINE",
        "AT_C",
        "CHR",
        "CHRTRAN",
        "CHRTRANC",
        "CMONTH",
        "CDOW",
        "DIFFERENCE",
        "GETWORDCOUNT",
        "GETWORDNUM",
        "LEFT",
        "LEFTC",
        "LEN",
        "LENC",
        "LIKE",
        "LIKEC",
        "LOWER",
        "LTRIM",
        "MLINE",
        "MEMLINES",
        "OCCURS",
        "PADL",
        "PADC",
        "PADR",
        "PROPER",
        "RAT",
        "RATC",
        "RATLINE",
        "REPLICATE",
        "RIGHT",
        "RIGHTC",
        "RTRIM",
        "SOUNDEX",
        "SPACE",
        "STR",
        "STRCONV",
        "STREXTRACT",
        "STRTRAN",
        "STUFF",
        "STUFFC",
        "SUBSTR",
        "SUBSTRC",
        "TEXTMERGE",
        "TRANSFORM",
        "TRIM",
        "UPPER",
        # -- Date / Time --
        "CTOD",
        "CTOT",
        "DATE",
        "DATETIME",
        "DAY",
        "DMY",
        "DOW",
        "DTOC",
        "DTOR",
        "DTOS",
        "DTOT",
        "GOMONTH",
        "HOUR",
        "MDY",
        "MINUTE",
        "MONTH",
        "QUARTER",
        "SEC",
        "SECONDS",
        "TIME",
        "TTOC",
        "TTOD",
        "WEEK",
        "YEAR",
        # -- Type / Conversion --
        "BINTOC",
        "CAST",
        "CTOBIN",
        "CPCONVERT",
        "CPCURRENT",
        "EMPTY",
        "EVALUATE",
        "EVL",
        "IIF",
        "ICASE",
        "ISALPHA",
        "ISBLANK",
        "ISDIGIT",
        "ISLEADBYTE",
        "ISLOWER",
        "ISNULL",
        "ISUPPER",
        "NVL",
        "TYPE",
        "VARTYPE",
        # -- File I/O --
        "ADDBS",
        "CURDIR",
        "DEFAULTEXT",
        "DIRECTORY",
        "DRIVETYPE",
        "FCHSIZE",
        "FCLOSE",
        "FCOUNT",
        "FCREATE",
        "FDATE",
        "FEOF",
        "FERROR",
        "FFLUSH",
        "FGETS",
        "FILE",
        "FILETOSTR",
        "FLDCOUNT",
        "FLOCK",
        "FOPEN",
        "FORCEEXT",
        "FORCEPATH",
        "FPUTS",
        "FREAD",
        "FSEEK",
        "FSIZE",
        "FTIME",
        "FULLPATH",
        "FWRITE",
        "GETDIR",
        "GETFILE",
        "HOME",
        "JUSTDRIVE",
        "JUSTEXT",
        "JUSTFNAME",
        "JUSTPATH",
        "JUSTSTEM",
        "LOCFILE",
        "PUTFILE",
        "STRTOFILE",
        # -- Cursor / Table --
        "ALIAS",
        "BOF",
        "CANDIDATE",
        "CDX",
        "CPDBF",
        "CURSORGETPROP",
        "CURSORSETPROP",
        "CURSORTOXML",
        "CURVAL",
        "DBF",
        "DBGETPROP",
        "DBSETPROP",
        "DBUSED",
        "DBC",
        "EOF",
        "FIELD",
        "FILTER",
        "FOUND",
        "GETFLDSTATE",
        "GETNEXTMODIFIED",
        "HEADER",
        "IDXCOLLATE",
        "INDBC",
        "INDEXSEEK",
        "ISEXCLUSIVE",
        "ISFLOCKED",
        "ISMARKED",
        "ISREADONLY",
        "ISRLOCKED",
        "KEY",
        "KEYMATCH",
        "LOCK",
        "LOOKUP",
        "LUPDATE",
        "MTON",
        "NTOM",
        "OLDVAL",
        "ORDER",
        "RECCOUNT",
        "RECNO",
        "RECSIZE",
        "RELATION",
        "REQUERY",
        "RLOCK",
        "SEEK",
        "SELECT",
        "SETFLDSTATE",
        "SQLEXEC",
        "TABLEUPDATE",
        "TABLEREVERT",
        "TAG",
        "TAGCOUNT",
        "TAGNO",
        "TARGET",
        "TXNLEVEL",
        "USED",
        "XMLTOCURSOR",
        "XMLUPDATEGRAM",
        # -- Array --
        "ACOPY",
        "ADATABASES",
        "ADBOBJECTS",
        "ADEL",
        "ADIR",
        "AELEMENT",
        "AERROR",
        "AEVENTS",
        "AFIELDS",
        "AFONT",
        "AGETCLASS",
        "AGETFILEVERSION",
        "AINS",
        "AINSTANCE",
        "ALANGUAGE",
        "ALEN",
        "ALINES",
        "AMEMBERS",
        "ANETRESOURCES",
        "APRINTERS",
        "APROCINFO",
        "ASCAN",
        "ASELOBJ",
        "ASESSIONS",
        "ASORT",
        "ASTACKINFO",
        "ASUBSCRIPT",
        "AUSED",
        "AVCXCLASSES",
        # -- Object / Class --
        "ACLASS",
        "ADDPROPERTY",
        "COMPOBJ",
        "COMPROP",
        "CREATEOBJECT",
        "DODEFAULT",
        "GETINTERFACE",
        "GETOBJECT",
        "GETPEM",
        "NEWOBJECT",
        "PEMSTATUS",
        # -- UI / Display --
        "BAR",
        "BARCOUNT",
        "BARPROMPT",
        "CAPSLOCK",
        "CNTBAR",
        "CNTPAD",
        "FONTMETRIC",
        "GETCOLOR",
        "GETCP",
        "GETEXPR",
        "GETFONT",
        "GETPICT",
        "GETPRINTER",
        "INKEY",
        "INPUTBOX",
        "INSMODE",
        "LASTKEY",
        "MCOL",
        "MDOWN",
        "MESSAGEBOX",
        "MROW",
        "MWINDOW",
        "NUMLOCK",
        "OBJNUM",
        "OBJTOCLIENT",
        "OBJVAR",
        "PAD",
        "PRMBAR",
        "PRMPAD",
        "PROMPT",
        "PRTINFO",
        "RGB",
        "RGBSCHEME",
        "ROW",
        "SCHEME",
        "SCOLS",
        "SKPBAR",
        "SKPPAD",
        "SROWS",
        "SYSMETRIC",
        "TXTWIDTH",
        "WBORDER",
        "WCHILD",
        "WCOLS",
        "WDOCKABLE",
        "WEXIST",
        "WFONT",
        "WLAST",
        "WLCOL",
        "WLROW",
        "WMAXIMUM",
        "WMINIMUM",
        "WONTOP",
        "WOUTPUT",
        "WPARENT",
        "WREAD",
        "WROWS",
        "WTITLE",
        "WVISIBLE",
        # -- System / Environment --
        "DISKSPACE",
        "EXECSCRIPT",
        "GETENV",
        "GETHOST",
        "LINENO",
        "MEMORY",
        "MESSAGE",
        "ON",
        "OS",
        "PARAMETERS",
        "PCOUNT",
        "PRINTSTATUS",
        "PROGRAM",
        "RDLEVEL",
        "SET",
        "SYS",
        "VERSION",
        # -- Bitwise --
        "BITAND",
        "BITCLEAR",
        "BITLSHIFT",
        "BITNOT",
        "BITOR",
        "BITRSHIFT",
        "BITSET",
        "BITTEST",
        "BITXOR",
        # -- Event binding --
        "BINDEVENT",
        "RAISEEVENT",
        "UNBINDEVENTS",
        # -- Miscellaneous --
        "ANSITOOEM",
        "BETWEEN",
        "CHRSAW",
        "INLIST",
        "OEMTOANSI",
        "TEXTWIDTH",
        "VARREAD",
    }
)

# Keywords that look like DO but aren't file calls
# Note: FORM is NOT here — DO FORM is handled separately by _RE_DO_FORM
_DO_KEYWORDS = frozenset({"CASE", "WHILE"})

_VFP_GENERIC_BASE_CLASSES = frozenset(
    {
        "CUSTOM",
        "SESSION",
        "FORM",
        "COMMANDBUTTON",
        "TEXTBOX",
        "LABEL",
        "CONTAINER",
        "PAGE",
        "PAGEFRAME",
        "GRID",
        "COLUMN",
        "HEADER",
        "COMBOBOX",
        "LISTBOX",
        "EDITBOX",
        "SPINNER",
        "TIMER",
        "IMAGE",
        "SHAPE",
        "LINE",
        "COMMANDGROUP",
        "OPTIONGROUP",
        "CHECKBOX",
        "OPTIONBUTTON",
    }
)

_PROPERTY_ASSIGNMENT_NON_NAMES = frozenset(
    {
        "IF",
        "DO",
        "FOR",
        "SET",
        "LOCAL",
        "PRIVATE",
        "PUBLIC",
        "STORE",
        "RETURN",
        "ENDFOR",
        "ENDIF",
        "ENDDO",
        "ELSE",
        "OTHERWISE",
        "CASE",
    }
)


def _function_calls(code: str) -> Iterator[str]:
    """Find unqualified calls after literal masking and logical operator normalization."""
    if head := _RE_EXPR_START.match(code):
        for call in _RE_EXPR_CALL.finditer(code[head.end() :]):
            yield call[1]
        return

    # Commands can take a computed name, as in ERASE(fileName).
    if not code.endswith(")") or not (call := _RE_STANDALONE_CALL.match(code)):
        return
    if call[1].upper() in {"DO", "USE", "ERASE", "DELETE"}:
        return
    # The outer parentheses must span the rest of the statement. In
    # particular, arr(i) = ROUND(x, 2) is an array assignment.
    depth = 1
    for char in code[call.end() : -1]:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return
    if depth == 1:
        yield call[1]


@dataclass
class _PrgSymbolState:
    parser_state: str = "TOP_LEVEL"
    current_class: str | None = None
    current_class_start: int | None = None
    current_class_base: str | None = None
    current_func: str | None = None
    current_func_start: int | None = None
    current_func_kind: str | None = None


@dataclass
class _PrgReferenceState:
    current_func: str | None = None
    current_class: str | None = None

    @property
    def source_name(self) -> str | None:
        if self.current_class and self.current_func:
            return f"{self.current_class}.{self.current_func}"
        if self.current_class:
            return self.current_class
        return self.current_func


# -- SCX/SCT binary parsing -------------------------------------------
# .SCX = DBF (dBASE) format with field descriptors for form elements
# .SCT = FPT (memo) format storing actual text/binary content
# Packed together by parse_file as: 4-byte-big-endian-scx-length + scx + sct


def _unpack_scx_sct(source: bytes) -> tuple[bytes, bytes]:
    """Split packed bytes back into (scx_bytes, sct_bytes)."""
    if len(source) < 4:
        return source, b""
    scx_len = struct.unpack(">I", source[:4])[0]
    scx_bytes = source[4 : 4 + scx_len]
    sct_bytes = source[4 + scx_len :]
    return scx_bytes, sct_bytes


def _get_fpt_block_size(sct_bytes: bytes) -> int:
    """Read FPT header block size (bytes 6-7, big-endian). Default 64."""
    if len(sct_bytes) < 8:
        return 64
    bs = struct.unpack(">H", sct_bytes[6:8])[0]
    return bs if bs > 0 else 64


def _read_fpt_memo(sct_bytes: bytes, block_num: int, block_size: int) -> bytes | None:
    """Read raw memo data from an FPT block reference."""
    if block_num == 0:
        return None
    offset = block_num * block_size
    if offset + 8 > len(sct_bytes):
        return None
    header = sct_bytes[offset : offset + 8]
    data_len = struct.unpack(">I", header[4:8])[0]
    if data_len == 0 or data_len > 10_000_000:
        return None
    end = offset + 8 + data_len
    if end > len(sct_bytes):
        return None
    return sct_bytes[offset + 8 : end]


def _read_fpt_memo_text(sct_bytes: bytes, block_num: int, block_size: int) -> str:
    """Read memo as decoded text using _decode_source."""
    data = _read_fpt_memo(sct_bytes, block_num, block_size)
    if data is None:
        return ""
    return _decode_source(data)


_MAX_SCX_RECORDS = 50_000  # Safety cap for corrupted headers


def _scx_get_char(rec_data, fields, name):
    """Read a character field from a DBF record."""
    if name in fields:
        fi = fields[name]
        start = fi["offset"]
        end = start + fi["size"]
        if end <= len(rec_data):
            return rec_data[start:end].decode("ascii", errors="replace").strip()
    return ""


def _scx_get_memo_ref(rec_data, fields, name):
    """Read a memo block reference from a DBF record."""
    if name in fields and fields[name]["type"] == "M":
        fi = fields[name]
        start = fi["offset"]
        if start + 4 <= len(rec_data):
            try:
                return struct.unpack("<I", rec_data[start : start + 4])[0]
            except struct.error:
                return 0
    return 0


def _scx_get_memo_text(rec_data, fields, name, sct_bytes, block_size, has_sct):
    """Read memo text from an FPT file for a given field."""
    if not has_sct:
        return ""
    ref = _scx_get_memo_ref(rec_data, fields, name)
    return _read_fpt_memo_text(sct_bytes, ref, block_size)


def _parse_single_scx_record(rec_num, rec_data, fields, sct_bytes, block_size, has_sct):
    """Parse a single SCX record from raw bytes."""
    deleted = rec_data[0] == ord("*")
    platform = _scx_get_char(rec_data, fields, "PLATFORM")

    def memo(name):
        return _scx_get_memo_text(rec_data, fields, name, sct_bytes, block_size, has_sct)

    return {
        "record_num": rec_num,
        "deleted": deleted,
        "platform": platform,
        "objname": memo("OBJNAME"),
        "parent": memo("PARENT"),
        "class_name": memo("CLASS"),
        "classloc": memo("CLASSLOC"),
        "baseclass": memo("BASECLASS"),
        "methods": memo("METHODS"),
        "methods_block": _scx_get_memo_ref(rec_data, fields, "METHODS"),
    }


def _parse_scx_records(scx_bytes: bytes, sct_bytes: bytes) -> list[dict]:
    """Parse DBF structure from .scx bytes, resolve memo fields from .sct.

    Returns list of record dicts with keys:
        record_num, deleted, platform, objname, parent, class_name,
        classloc, baseclass, methods, methods_block
    """
    if len(scx_bytes) < 32:
        return []

    # DBF header
    version = scx_bytes[0]
    valid_versions = {
        0x02,
        0x03,
        0x04,
        0x05,
        0x30,
        0x31,
        0x32,
        0x43,
        0x63,
        0x83,
        0x8B,
        0xCB,
        0xF5,
        0xFB,
    }
    if version not in valid_versions:
        return []

    try:
        num_records = struct.unpack("<I", scx_bytes[4:8])[0]
        header_size = struct.unpack("<H", scx_bytes[8:10])[0]
        record_size = struct.unpack("<H", scx_bytes[10:12])[0]
    except struct.error:
        return []

    if record_size == 0 or num_records == 0:
        return []
    if header_size < 32:
        return []
    if num_records > _MAX_SCX_RECORDS:
        log.warning("SCX claims %d records (capped at %d)", num_records, _MAX_SCX_RECORDS)
        num_records = _MAX_SCX_RECORDS

    # Parse field descriptors (starting at byte 32)
    fields: dict[str, dict] = {}
    pos = 32
    while pos + 32 <= min(len(scx_bytes), header_size):
        if scx_bytes[pos] == 0x0D:
            break
        try:
            name = scx_bytes[pos : pos + 11].split(b"\x00")[0].decode("ascii", errors="replace")
            ftype = chr(scx_bytes[pos + 11])
            displacement = struct.unpack("<I", scx_bytes[pos + 12 : pos + 16])[0]
            size = scx_bytes[pos + 16]
        except (struct.error, IndexError):
            break
        if displacement < record_size:
            fields[name] = {"type": ftype, "offset": displacement, "size": size}
        pos += 32

    block_size = _get_fpt_block_size(sct_bytes) if sct_bytes else 64
    has_sct = len(sct_bytes) >= 512

    records = []
    for rec_num in range(num_records):
        rec_offset = header_size + rec_num * record_size
        if rec_offset + record_size > len(scx_bytes):
            break
        rec_data = scx_bytes[rec_offset : rec_offset + record_size]
        try:
            rec = _parse_single_scx_record(rec_num, rec_data, fields, sct_bytes, block_size, has_sct)
            records.append(rec)
        except Exception as exc:
            log.debug("Skipping SCX record %d: %s", rec_num, exc)
            continue

    return records


def _load_scx_records(source: bytes, file_path: str) -> list[dict] | None:
    """Unpack and parse a packed .scx/.sct blob.

    Returns the parsed records, or None if the binary cannot be parsed.
    Centralizes the parse+exception handling so callers share one failure mode.
    """
    try:
        scx_bytes, sct_bytes = _unpack_scx_sct(source)
        return _parse_scx_records(scx_bytes, sct_bytes)
    except Exception as exc:
        log.debug("SCX parse error for %s: %s", file_path, exc)
        return None


def _vcx_declarations(records: list[dict]) -> dict[str, dict]:
    """Top-level named VCX records declare classes, nested records describe controls."""
    declarations = {}
    for rec in records:
        if rec["deleted"] or rec["platform"].strip().upper() == "COMMENT" or rec["parent"].strip():
            continue
        name = rec["objname"].strip()
        if name:
            declarations.setdefault(name.casefold(), rec)
    return declarations


def _iter_scx_controls(records: list[dict]) -> Iterator[tuple[str, int, str, list[dict]]]:
    """Yield control-level method context for non-deleted SCX records.

    Yields tuples of (control_path, record_num, classloc, procedures).
    Keeps the record-filtering, control-path construction, and procedure
    extraction in one place so symbols and references derive identical scopes.
    """
    for rec in records:
        if rec["deleted"] or rec["platform"].strip().upper() == "COMMENT":
            continue
        objname = rec["objname"]
        parent = rec["parent"]
        control_path = f"{parent}.{objname}" if parent else objname
        methods_text = rec["methods"]
        procs = _extract_procedures(methods_text) if methods_text else []
        yield control_path, rec["record_num"], rec["classloc"], procs


def _routine_keyword(keyword: str) -> str:
    return "PROCEDURE" if keyword.upper().startswith("PROC") else "FUNCTION"


def _program_end(lines: list[str]) -> int:
    """Keep the executable prefix of a PRG/MPR that also defines routines."""
    has_code = False
    for i, line in enumerate(lines):
        if _RE_FUNC.match(line) or _RE_CLASS.match(line):
            return i if has_code else 0
        if line and not line.startswith("#"):
            has_code = True
    return len(lines)


def _static_file(operand: str) -> str:
    """Do not resolve computed name expressions or macros as file literals."""
    if "&" in operand or ("(" in operand and not _RE_LITERAL.fullmatch(operand)):
        return ""
    return operand.strip("'\"[]")


def _extract_procedures(methods_text: str) -> list[dict]:
    """Split a METHODS field, preserving zero-based physical line slots."""
    if not methods_text:
        return []
    lines = _logical_lines(methods_text)
    procedures: list[dict] = []
    current = None

    def finish(stop):
        if current is not None:
            current["line_stop"] = stop
            current["code"] = "\n".join(lines[current["line_start"] : stop])
            procedures.append(current)

    for i, line in enumerate(lines):
        if match := _RE_FUNC.match(line):
            finish(i)
            current = {"type": _routine_keyword(match[1]), "name": match[2], "line_start": i}
        elif _RE_ENDFUNC.match(line):
            finish(i + 1)
            current = None
    finish(len(lines))  # final procedure can omit ENDPROC
    return procedures


@dataclass(frozen=True, slots=True)
class FoxProMethod:
    """Half-open byte range in the original SCT/VCT file, including the final line break."""

    qualified_name: str
    record_index: int
    procedure_index: int
    memo_byte_start: int
    memo_byte_end_exclusive: int
    logical_source_sha256: str

    @property
    def synthetic_line(self) -> int:
        return self.record_index * 1000 + self.procedure_index


def _memo_line_offsets(raw: bytes, base: int) -> list[int]:
    """Map physical line slots to original bytes before any logical-line normalization."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        # A bytewise LF search in UTF-16 also matches unrelated code units.
        text = raw.decode("utf-16")
        offsets = [base + 2]
        previous = 0
        for match in re.finditer(r"\r\n|[\r\n]", text):
            offsets.append(offsets[-1] + len(text[previous : match.end()].encode("utf-16-le")))
            previous = match.end()
    else:
        offsets = [base + (3 if raw.startswith(b"\xef\xbb\xbf") else 0)]
        offsets.extend(base + m.end() for m in re.finditer(rb"\r\n|[\r\n]", raw))
    offsets.append(base + len(raw))
    return offsets


def _memo_methods(packed: bytes, file_path: str, *, strict: bool = False) -> Iterator[tuple[FoxProMethod, str]]:
    table, memo = _unpack_scx_sct(packed)
    records = _parse_scx_records(table, memo)
    if strict and (len(memo) < 512 or not records or len(records) != struct.unpack_from("<I", table, 4)[0]):
        raise ValueError("Incomplete FoxPro source or companion memo")
    stem, suffix = os.path.splitext(os.path.basename(file_path))
    if suffix.lower() == ".vcx" and not _vcx_declarations(records):
        if strict:
            raise ValueError("No class declaration in FoxPro library")
        return
    blocks = {r["record_num"]: r["methods_block"] for r in records}
    size = _get_fpt_block_size(memo)
    for control, record, _, procedures in _iter_scx_controls(records):
        if strict and blocks[record] and not records[record]["methods"]:
            raise ValueError("Incomplete FoxPro method memo")
        if not procedures:
            continue
        block = blocks[record]
        start = block * size
        if start < 512 or memo[start : start + 4] != b"\x00\x00\x00\x01":
            if strict:
                raise ValueError("Invalid FoxPro method block")
            continue  # header or non-text FPT block
        raw = _read_fpt_memo(memo, block, size)
        if not raw:
            continue
        offsets = _memo_line_offsets(raw, start + 8)
        prefix = f"{stem}.{control}" if control else stem
        for ordinal, proc in enumerate(procedures):
            method = FoxProMethod(
                f"{prefix}.{proc['name']}",
                record,
                ordinal,
                offsets[proc["line_start"]],
                offsets[proc["line_stop"]],
                hashlib.sha256(proc["code"].encode("utf-8")).hexdigest(),
            )
            yield method, proc["code"]


class FoxProMethodIndex:
    """Build once per packed table/memo snapshot. Resolve ranges without reading disk.

    Offsets are zero-based in the companion file, never the packed representation.
    Match only a nonempty range wholly contained in one unambiguous method.
    """

    def __init__(self, packed: bytes, file_path: str):
        ordered = sorted((m for m, _ in _memo_methods(packed, file_path)), key=lambda m: m.memo_byte_start)
        self._names: dict[str, FoxProMethod | None] = {}
        self._methods: list[FoxProMethod] = []
        self._starts: list[int] = []
        previous_end = 0
        for i, method in enumerate(ordered):
            name = method.qualified_name.casefold()
            # Two active records can point at the same bytes. Discard both.
            overlaps = method.memo_byte_start < previous_end or (
                i + 1 < len(ordered) and ordered[i + 1].memo_byte_start < method.memo_byte_end_exclusive
            )
            previous_end = max(previous_end, method.memo_byte_end_exclusive)
            self._names[name] = None if overlaps or name in self._names else method
            if not overlaps:
                self._methods.append(method)
                self._starts.append(method.memo_byte_start)

    def by_name(self, qualified_name: str) -> FoxProMethod | None:
        """Return a unique qualified method, using FoxPro's case-insensitive spelling."""
        return self._names.get(qualified_name.casefold())

    def locate(self, start: int, end_exclusive: int) -> FoxProMethod | None:
        """Return the method containing [start, end_exclusive), in logarithmic time."""
        i = bisect_right(self._starts, start) - 1
        if i >= 0 and start < end_exclusive <= self._methods[i].memo_byte_end_exclusive:
            return self._methods[i]
        return None


_RE_ASSIGNMENT_BOUNDARY = re.compile(r"[(),]|\b(?:WHERE|FROM|FOR|WHILE)\b", re.IGNORECASE)


def _field_assignments(text: str) -> Iterator[str]:
    """Split masked SET/WITH lists at outer commas, stopping before conditions."""
    start = depth = 0
    for token in _RE_ASSIGNMENT_BOUNDARY.finditer(text):
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            depth -= 1
        elif depth == 0:
            yield text[start : token.start()].strip()
            if token[0] != ",":
                return
            start = token.end()
    yield text[start:].strip()


def _checked_memo_methods(packed: bytes, path: Path) -> list[tuple[FoxProMethod, str]]:
    methods = sorted(_memo_methods(packed, str(path), strict=True), key=lambda pair: pair[0].memo_byte_start)
    for i, (method, _) in enumerate(methods):
        if i and method.memo_byte_start < methods[i - 1][0].memo_byte_end_exclusive:
            raise ValueError("Overlapping FoxPro method ranges")
    return methods


_FRAME_CALLS = {
    "rounding": ("ROUND", "INT", "CEILING", "FLOOR"),
    "window": ("MESSAGEBOX", "INPUTBOX", "GETFILE", "PUTFILE"),
    "file_read": ("FOPEN", "FREAD", "FILETOSTR", "FILE", "FGETS"),
    "file_write": ("FCREATE", "FWRITE", "STRTOFILE", "FPUTS"),
    "construction": ("CREATEOBJECT", "NEWOBJECT"),
    "connection": ("SQLCONNECT", "SQLSTRINGCONNECT", "SQLEXEC", "SQLDISCONNECT"),
    "order": ("SEEK", "RECNO", "EOF", "BOF", "FOUND"),
    "dynamic": ("EVALUATE", "EXECSCRIPT"),
}
_FRAME_KINDS = {name: kind for kind, names in _FRAME_CALLS.items() for name in names}
_FRAME_NAME = r"[a-z_]\w*"
_FRAME_ALIAS = rf"({_FRAME_NAME})(?![\w.&])"
_FRAME_CALL_SUFFIX = re.compile(r"\s*\(")
_FRAME_UNRESOLVED = {"dynamic", "implicit_write"}
_FRAME_PRIORITY = {
    "input": 0,
    "public": 0,
    "private": 0,
    **dict.fromkeys(_FRAME_UNRESOLVED, 1),
    "window": 2,
    "connection": 2,
    "file_write": 2,
    "file_read": 2,
    "rounding": 2,
    "member": 4,
}
_FRAME_FIELD = re.compile(rf"(?:({_FRAME_NAME})\s*(?:\.|->)\s*)?({_FRAME_NAME})\s+WITH\b", re.I)


def _frame_expressions(code: str, arrays: set[str]) -> Iterator[tuple[str, str]]:
    """Keep ambiguous dotted members separate from alias->field and explicit built-in calls."""
    for hit in re.finditer(rf"(?<![\w.])({_FRAME_NAME})(\.|->)({_FRAME_NAME})\b", code, re.I):
        name = f"{hit[1]}.{hit[3]}"
        if hit[1].casefold() == "m":
            yield "memory", hit[3]
        elif _FRAME_CALL_SUFFIX.match(code, hit.end()):
            if hit[2] == ".":
                yield "method_call", name
        elif hit[2] == "->":
            yield "field_reference", name
        else:
            assignment = hit.start() == 0 and re.match(r"\s*=(?!=)", code[hit.end() :])
            yield "member_write" if assignment else "member", name
    for hit in re.finditer(rf"(?<![\w.>])({_FRAME_NAME})\s*\(", code, re.I):
        name = hit[1].upper()
        if name in _FRAME_KINDS and name.casefold() not in arrays:
            yield _FRAME_KINDS[name], name
    for call in _function_calls(code):
        if call.upper() not in _VFP_BUILTINS and call.upper() not in _FRAME_KINDS and call.casefold() not in arrays:
            yield "call", call


def _frame_signals(statement: str, arrays: set[str]) -> Iterator[tuple[str, str]]:
    """Recognize selected VFP spellings, without carrying state across branches or calls."""
    code = _RE_DOTTED_LOGICAL.sub(r" \1 ", _RE_LITERAL.sub("''", statement))
    if _RE_ARRAY_DECLARATION.match(statement):
        arrays.update(name[1].casefold() for name in _RE_ARRAY_NAME.finditer(statement))
    declaration = re.match(r"^(LPARAMETERS|PARAMETERS|PUBLIC|PRIVATE)\s+(.*)", code, re.I)
    routine = _RE_FUNC.match(code)
    if routine or declaration:
        if routine:
            args = re.match(r"\s*\((.*)\)", code[routine.end() :])
            if not args:
                return
            kind, names = "input", args[1]
        else:
            scope = declaration[1].lower()
            kind, names = ("input" if scope.endswith("parameters") else scope), declaration[2]
        for part in _field_assignments(names):
            name = re.match(rf"(?:ARRAY\s+)?{_FRAME_ALIAS}", part, re.I)
            if name and name[1].upper() not in {"ALL", "LIKE", "EXCEPT"}:
                yield kind, name[1]
            else:
                yield "dynamic", kind.upper()
        return

    if "&" in code:
        command = re.match(_FRAME_NAME, code, re.I)
        yield "dynamic", command[0].upper() if command else "MACRO"
        return
    if _RE_ARRAY_DECLARATION.match(code):
        return
    yield from _frame_expressions(code, arrays)
    if re.search(r"(?<![\w.])THISFORM(?:SET)?\.", code, re.I):
        yield "window", "THISFORM"
    if _RE_DO_FORM.match(code):
        yield "window", "DO FORM"
    elif match := _RE_DO_FILE.match(code):
        if match[1].upper() not in {"CASE", "WHILE"}:
            yield "call", match[1]
    elif re.match(r"^DO\s+\(", code, re.I):
        yield "dynamic", "DO"

    order = re.match(r"^(SET\s+ORDER|GO(?:TO)?\s+(?:TOP|BOTTOM)|SCAN|SEEK|LOCATE|SKIP)\b", code, re.I)
    if order:
        yield "order", " ".join(order[1].upper().split())

    yield from _frame_data_operations(code)


def _frame_data_operations(code: str) -> Iterator[tuple[str, str]]:
    """Only explicit targets bind writes. A previous SELECT may be on a different path."""
    if re.match(r"^SELECT\s+", code, re.I):
        if area := re.fullmatch(rf"SELECT\s+({_FRAME_NAME}|\d+)", code, re.I):
            yield "work_area", area[1]
        elif re.search(r"\bFROM\s+", code, re.I):
            for source in re.finditer(r"\b(?:FROM|JOIN)\s+(\S+)", code, re.I):
                if re.fullmatch(_FRAME_NAME, source[1], re.I):
                    yield "table_read", source[1]
                else:
                    yield "dynamic", "FROM"
        else:
            yield "dynamic", "SELECT"
    if cursor := re.search(rf"\b(?:CREATE|INTO)\s+CURSOR\s+{_FRAME_ALIAS}", code, re.I):
        yield "cursor", cursor[1]
    if opened := re.match(rf"USE\s+{_FRAME_ALIAS}", code, re.I):
        if opened[1].upper() != "IN":
            yield "table_open", opened[1]
        if alias := re.search(rf"\s+ALIAS\s+{_FRAME_ALIAS}", code, re.I):
            yield "work_area", alias[1]
    elif re.match(r"USE\s+", code, re.I):
        yield "dynamic", "USE"

    if update := re.match(rf"(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+{_FRAME_ALIAS}", code, re.I):
        yield "table_write", update[1]
    elif re.match(r"(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+", code, re.I):
        yield "dynamic", "SQL WRITE"
    elif replace := re.match(r"REPL(?:ACE)?\s+(?:(?:ALL|REST)\s+)?", code, re.I):
        bound = re.search(rf"\s+IN\s+({_FRAME_NAME})$", code, re.I)
        for part in _field_assignments(code[replace.end() :]):
            field = _FRAME_FIELD.match(part)
            if not field:
                yield "dynamic", "REPLACE"
            elif alias := field[1] or (bound and bound[1]):
                yield "field_write", f"{alias}.{field[2]}"
            else:
                yield "implicit_write", field[2]
    elif mutation := re.match(r"^(APPEND\s+BLANK|DELETE|RECALL|GATHER|ZAP)\b", code, re.I):
        if bound := re.search(rf"\s+IN\s+({_FRAME_NAME})$", code, re.I):
            yield "table_write", bound[1]
        else:
            yield "implicit_write", mutation[1].upper()


def foxpro_procedure_frame(
    path: Path, name: str, digest: str, qualified: str, start: int, end: int, limit: int
) -> tuple[dict, dict]:
    """Bind the indexed definition to current program or paired memo bytes before scanning."""
    from roam.index.parser import FOXPRO_MEMO_SUFFIXES, _find_sct_path, _pack_scx_sct

    maximum = 8 * 1024 * 1024
    if path.stat().st_size > maximum:
        raise ValueError("Choose a FoxPro source file up to 8 MiB")
    source = path.read_bytes()
    suffix = path.suffix.lower()
    paired = suffix in FOXPRO_MEMO_SUFFIXES
    if paired:
        companion = _find_sct_path(path)
        if companion is None or not 0 < companion.stat().st_size <= maximum:
            raise ValueError("Supply one matching FoxPro memo file up to 8 MiB and run roam index")
        source = _pack_scx_sct(path, source, report=False)
    elif suffix not in (".prg", ".mpr"):
        raise ValueError("Choose an indexed FoxPro program, menu, form or class library")
    if hashlib.sha256(source).hexdigest() != digest:
        raise ValueError("FoxPro source differs from the indexed snapshot. Run roam index")
    fields = {"sha256": digest, "qualified_name": qualified}
    if paired:
        methods = [
            (method, code)
            for method, code in _checked_memo_methods(source, path)
            if method.qualified_name.casefold() == name.casefold()
        ]
        if len(methods) != 1:
            raise ValueError("Choose a unique, fully qualified FoxPro method")
        method, code = methods[0]
        if method.qualified_name != qualified or method.synthetic_line != start:
            raise ValueError("FoxPro method differs from the index. Run roam index")
        table, memo = _unpack_scx_sct(source)
        fields.update(
            line_kind="method_relative",
            foxpro_method=asdict(method),
            table_sha256=hashlib.sha256(table).hexdigest(),
            memo_sha256=hashlib.sha256(memo).hexdigest(),
        )
        lines = enumerate(code.split("\n"), 1)
    else:
        matches = [
            symbol
            for symbol in FoxProExtractor().extract_symbols(None, source, str(path))
            if symbol["kind"] in {"function", "method"}
            and name.casefold() in {symbol["name"].casefold(), symbol["qualified_name"].casefold()}
        ]
        if len(matches) != 1 or any(
            matches[0][key] != expected
            for key, expected in (("qualified_name", qualified), ("line_start", start), ("line_end", end))
        ):
            raise ValueError("Choose a unique FoxPro procedure and run roam index")
        fields.update(line_kind="physical", line_start=start, line_end=end)
        lines = enumerate(_logical_lines(_decode_source(source))[start - 1 : end], start)

    groups = {}
    arrays = set()
    unresolved = 0
    for number, statement in lines:
        if not statement or statement.startswith("#"):
            continue
        unknown = False
        for kind, spelling in _frame_signals(statement, arrays):
            unknown |= kind in _FRAME_UNRESOLVED
            key = kind, spelling.casefold()
            group = groups.setdefault(key, {"kind": kind, "name": spelling, "line": number, "count": 0})
            group["count"] += 1
        unresolved += unknown
    # Do not let a long list of ambiguous members hide late unresolved writes.
    ordered = sorted(groups.values(), key=lambda item: _FRAME_PRIORITY.get(item["kind"], 3))
    items = ordered[: min(limit or 512, 512)]
    omitted = len(groups) - len(items)
    summary = {
        "verdict": (
            f"FoxPro static review: {len(groups)} group{'s' if len(groups) != 1 else ''}, "
            f"{unresolved} unresolved statement{'s' if unresolved != 1 else ''}, {omitted} omitted"
        ),
        "partial_success": bool(unresolved or omitted),
        "unresolved_statements": unresolved,
        "total_groups": len(groups),
        "omitted": omitted,
    }
    fields.update(
        observations=items,
        definition=(
            "Selected lexical hints grouped by kind and case-insensitive spelling. Count includes repeated matches. "
            "Lines mark the first statement, starting at 1 in the program or method. Inputs, declarations and "
            "unresolved operations appear first. At most 512 groups. "
            "Dotted members may be fields or properties. Review implicit writes and recognized dynamic expressions. "
            "Check runtime work areas, data flow, calls and side effects separately. "
            "Absence of hints cannot establish isolation."
        ),
    )
    return summary, fields


def iter_foxpro_field_refs(path: Path, table: str, column: str) -> Iterator[dict]:
    """Yield one static field observation per statement in a program or paired source.

    Writes require a named UPDATE target, REPLACE ... IN alias, or an
    explicit REPLACE target. A write takes precedence over a reference to
    the same field on that statement. No selected work area is inferred.
    A reference records an explicit alias spelling. It cannot establish the
    runtime work area or whether a dotted receiver is an object. Method lines
    are one-based relative to the declaration. Byte ranges cover the whole
    method in the companion memo, as in FoxProMethodIndex.
    """
    from roam.index.parser import FOXPRO_MEMO_SUFFIXES, _pack_scx_sct

    if not all(re.fullmatch(r"[a-zA-Z_]\w*", name) for name in (table, column)):
        raise ValueError("Use simple FoxPro alias and field names")
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".prg", ".mpr", *FOXPRO_MEMO_SUFFIXES) or path.is_symlink():
        raise ValueError("Use a FoxPro program, menu, form or class library")
    alias = rf"{re.escape(table)}\s*(?:\.|->)\s*"
    field = re.escape(column)
    explicit = re.compile(rf"(?<![\w.&])(?<!->){alias}{field}\b(?!\s*(?:\(|\.|->))", re.IGNORECASE)
    update = re.compile(rf"^UPDATE\s+{re.escape(table)}\s+SET\s+", re.IGNORECASE)
    set_field = re.compile(rf"(?:{alias})?{field}\s*=(?!=)", re.IGNORECASE)
    replace = re.compile(r"^REPL(?:ACE)?\s+(?:(?:ALL|REST)\s+)?", re.IGNORECASE)
    in_alias = re.compile(rf"\s+IN\s+{re.escape(table)}$", re.IGNORECASE)
    replace_qualified = re.compile(rf"{alias}{field}\s+WITH\b", re.IGNORECASE)
    replace_bare = re.compile(rf"{field}\s+WITH\b", re.IGNORECASE)
    table_key, field_key = table.casefold(), column.casefold()

    def classify(statement: str) -> str | None:
        folded = statement.casefold()
        if table_key not in folded or field_key not in folded or statement.startswith("#") or _RE_FUNC.match(statement):
            return None
        code = _RE_DOTTED_LOGICAL.sub(r" \1 ", _RE_LITERAL.sub("''", statement))
        if command := update.match(code):
            if any(set_field.match(part) for part in _field_assignments(code[command.end() :])):
                return "write"
        elif command := replace.match(code):
            bound = in_alias.search(code)
            for part in _field_assignments(code[command.end() :]):
                if replace_qualified.match(part) or (bound and replace_bare.match(part)):
                    return "write"
        if explicit.search(code):
            return "reference"
        return None

    raw = path.read_bytes()
    if suffix in FOXPRO_MEMO_SUFFIXES:
        packed = _pack_scx_sct(path, raw, report=False)
        methods = _checked_memo_methods(packed, path)
        for method, code in methods:
            for number, statement in enumerate(code.split("\n"), 1):
                if kind := classify(statement):
                    yield {
                        **asdict(method),
                        "line": method.synthetic_line,
                        "line_kind": "synthetic",
                        "method_line": number,
                        "kind": kind,
                    }
        return

    scope = _PrgReferenceState()
    extractor = FoxProExtractor()
    for number, statement in enumerate(_logical_lines(_decode_source(raw)), 1):
        if not statement or extractor._consume_prg_reference_scope_line(statement, number, scope, []):
            continue
        if kind := classify(statement):
            yield {
                "qualified_name": scope.source_name or path.stem,
                "line": number,
                "line_kind": "physical",
                "kind": kind,
            }


class FoxProExtractor(LanguageExtractor):
    """Regex-only extractor for Visual FoxPro programs, forms and class libraries."""

    VERSION = "1.2.0"

    # W1456: VFP identifiers fold case — ``MyProc``, ``myproc`` and
    # ``MYPROC`` all name the same routine. This is what licenses the
    # relation resolver's case-folded fallback match, and it is licensed
    # for THIS language only (see LanguageExtractor.case_insensitive_identifiers).
    case_insensitive_identifiers: bool = True

    @property
    def language_name(self) -> str:
        return "foxpro"

    @property
    def file_extensions(self) -> list[str]:
        return [".prg", ".mpr", ".scx", ".vcx"]

    def extract_symbols(self, tree, source: bytes, file_path: str) -> list[dict]:
        if file_path.lower().endswith((".scx", ".vcx")):
            return self._extract_scx_symbols(source, file_path)
        return self._extract_prg_symbols(source, file_path)

    def _extract_prg_symbols(self, source: bytes, file_path: str) -> list[dict]:
        lines = _logical_lines(_decode_source(source))
        symbols: list[dict] = []
        state = _PrgSymbolState()
        program_end = _program_end(lines)
        if program_end:
            stem = os.path.splitext(os.path.basename(file_path))[0]
            symbols.append(self._make_prg_file_symbol(name=stem, line_end=program_end))

        for line_num, line in enumerate(lines, 1):
            if line:
                self._consume_prg_symbol_line(line, line_num, state, symbols)

        self._close_prg_func_at(symbols, state, len(lines))
        self._close_prg_class_at(symbols, state, len(lines))
        return symbols

    def _consume_prg_symbol_line(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> None:
        (
            self._handle_prg_enddefine(stripped, line_no, state, symbols)
            or self._handle_prg_endfunc(stripped, line_no, state, symbols)
            or self._handle_prg_class(stripped, line_no, state, symbols)
            or self._handle_prg_routine(stripped, line_no, state, symbols)
            or self._handle_prg_constant(stripped, line_no, symbols)
            or self._handle_prg_property(stripped, line_no, state, symbols)
        )

    def _close_prg_func_at(
        self,
        symbols: list[dict],
        state: _PrgSymbolState,
        end_line: int,
    ) -> None:
        if state.current_func and state.current_func_start is not None:
            symbols.append(
                self._make_prg_routine_symbol(
                    name=state.current_func,
                    line_start=state.current_func_start,
                    line_end=end_line,
                    class_name=state.current_class,
                    routine_keyword=state.current_func_kind,
                )
            )
        state.current_func = None
        state.current_func_start = None
        state.current_func_kind = None

    def _close_prg_class_at(
        self,
        symbols: list[dict],
        state: _PrgSymbolState,
        end_line: int,
    ) -> None:
        if state.current_class and state.current_class_start is not None:
            symbols.append(
                self._make_prg_class_symbol(
                    name=state.current_class,
                    line_start=state.current_class_start,
                    line_end=end_line,
                    base_name=state.current_class_base,
                )
            )
        state.current_class = None
        state.current_class_start = None
        state.current_class_base = None

    def _handle_prg_enddefine(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> bool:
        if not _RE_ENDDEFINE.match(stripped):
            return False
        self._close_prg_func_at(symbols, state, line_no)
        self._close_prg_class_at(symbols, state, line_no)
        state.parser_state = "TOP_LEVEL"
        return True

    def _handle_prg_endfunc(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> bool:
        if not _RE_ENDFUNC.match(stripped):
            return False
        self._close_prg_func_at(symbols, state, line_no)
        state.parser_state = "IN_CLASS" if state.current_class else "TOP_LEVEL"
        return True

    def _handle_prg_class(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> bool:
        m = _RE_CLASS.match(stripped)
        if not m:
            return False
        self._close_prg_func_at(symbols, state, line_no - 1)
        state.current_class = m.group(1)
        state.current_class_base = m.group(2)
        state.current_class_start = line_no
        state.parser_state = "IN_CLASS"
        return True

    def _handle_prg_routine(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> bool:
        m = _RE_FUNC.match(stripped)
        if not m:
            return False
        self._close_prg_func_at(symbols, state, line_no - 1)
        state.current_func = m.group(2)
        state.current_func_start = line_no
        state.current_func_kind = _routine_keyword(m[1])
        if state.current_class:
            state.parser_state = "IN_METHOD"
        return True

    def _handle_prg_constant(
        self,
        stripped: str,
        line_no: int,
        symbols: list[dict],
    ) -> bool:
        m = _RE_DEFINE_CONST.match(stripped)
        if not m:
            return False
        symbols.append(
            self._make_prg_constant_symbol(
                name=m.group(1),
                value=m.group(2),
                line_start=line_no,
            )
        )
        return True

    def _handle_prg_property(
        self,
        stripped: str,
        line_no: int,
        state: _PrgSymbolState,
        symbols: list[dict],
    ) -> bool:
        if state.parser_state != "IN_CLASS" or state.current_func is not None:
            return False
        m = _RE_PROPERTY.match(stripped)
        if not m:
            return False
        prop_name = m.group(1)
        if prop_name.upper() in _PROPERTY_ASSIGNMENT_NON_NAMES:
            return False
        symbols.append(
            self._make_prg_property_symbol(
                name=prop_name,
                value=m.group(2),
                line_start=line_no,
                class_name=state.current_class,
            )
        )
        return True

    def _make_prg_routine_symbol(
        self,
        *,
        name: str,
        line_start: int,
        line_end: int,
        class_name: str | None,
        routine_keyword: str | None,
    ) -> dict:
        kind = "method" if class_name else "function"
        qualified_name = f"{class_name}.{name}" if class_name else name
        return self._make_symbol(
            name=name,
            kind=kind,
            line_start=line_start,
            line_end=line_end,
            qualified_name=qualified_name,
            signature=f"{(routine_keyword or 'FUNCTION').upper()} {name}",
            visibility="public",
            is_exported=True,
            parent_name=class_name,
        )

    def _make_prg_class_symbol(
        self,
        *,
        name: str,
        line_start: int,
        line_end: int,
        base_name: str | None,
    ) -> dict:
        return self._make_symbol(
            name=name,
            kind="class",
            line_start=line_start,
            line_end=line_end,
            signature=f"DEFINE CLASS {name} AS {base_name or 'Custom'}",
            visibility="public",
            is_exported=True,
        )

    def _make_prg_constant_symbol(
        self,
        *,
        name: str,
        value: str,
        line_start: int,
    ) -> dict:
        return self._make_symbol(
            name=name,
            kind="constant",
            line_start=line_start,
            line_end=line_start,
            signature=f"#DEFINE {name} {value.strip()[:60]}",
            visibility="public",
            is_exported=True,
        )

    def _make_prg_property_symbol(
        self,
        *,
        name: str,
        value: str,
        line_start: int,
        class_name: str | None,
    ) -> dict:
        return self._make_symbol(
            name=name,
            kind="property",
            line_start=line_start,
            line_end=line_start,
            qualified_name=f"{class_name}.{name}" if class_name else name,
            signature=f"{name} = {value.strip()[:40]}",
            visibility="public",
            is_exported=True,
            parent_name=class_name,
        )

    def _make_prg_file_symbol(
        self,
        *,
        name: str,
        line_end: int,
    ) -> dict:
        return self._make_symbol(
            name=name,
            kind="function",
            line_start=1,
            line_end=line_end,
            signature=f"DO {name}",
            visibility="public",
            is_exported=True,
        )

    def extract_references(self, tree, source: bytes, file_path: str) -> list[dict]:
        if file_path.lower().endswith((".scx", ".vcx")):
            return self._extract_scx_references(source, file_path)
        lines = _logical_lines(_decode_source(source))
        refs: list[dict] = []
        state = _PrgReferenceState()
        if _program_end(lines):
            state.current_func = os.path.splitext(os.path.basename(file_path))[0]
        arrays: set[str] = set()

        for line_num, line in enumerate(lines, 1):
            if not line:
                continue
            if self._consume_prg_reference_scope_line(line, line_num, state, refs):
                arrays.clear()
                continue
            self._code_line_refs(line, line_num, state.source_name, refs, arrays)

        return refs

    def _consume_prg_reference_scope_line(
        self,
        stripped: str,
        line_no: int,
        state: _PrgReferenceState,
        refs: list[dict],
    ) -> bool:
        m = _RE_CLASS.match(stripped)
        if m:
            state.current_class = m.group(1)
            state.current_func = None
            base = m.group(2)
            if base.upper() not in _VFP_GENERIC_BASE_CLASSES:
                refs.append(
                    self._make_reference(
                        target_name=base,
                        kind="inherits",
                        line=line_no,
                        source_name=state.current_class,
                    )
                )
            return True

        m = _RE_FUNC.match(stripped)
        if m:
            state.current_func = m.group(2)
            return True

        if _RE_ENDFUNC.match(stripped):
            state.current_func = None
            return True

        if _RE_ENDDEFINE.match(stripped):
            state.current_class = None
            state.current_func = None
            return True

        return False

    # -- SCX form support ----------------------------------------------

    def _extract_scx_symbols(self, source: bytes, file_path: str) -> list[dict]:
        """Extract symbols from a packed .scx/.sct or .vcx/.vct binary.

        Creates:
        - A form/library symbol (filename stem) and actual VCX class declarations
        - Method symbols for each PROCEDURE/FUNCTION in each control's Methods
        Qualified names: FormName.ControlName.MethodName
        Synthetic line numbers: record_num * 1000 + proc_idx (stable, ordered)
        """
        records = _load_scx_records(source, file_path)
        if records is None:
            return []

        form_name = os.path.splitext(os.path.basename(file_path))[0]
        symbols: list[dict] = []

        is_library = file_path.lower().endswith(".vcx")
        classes = _vcx_declarations(records) if is_library else {}
        if is_library and not classes:
            # A missing memo cannot establish a class with the filename's spelling.
            return []
        end = max(len(records) * 1000, 1)
        # A class with the library's own name must not compete with a second
        # synthetic declaration during name resolution.
        if form_name.casefold() not in classes:
            symbols.append(
                self._make_symbol(
                    name=form_name,
                    kind="class",
                    line_start=1,
                    line_end=end,
                    signature=f"CLASSLIB {form_name}" if is_library else f"FORM {form_name}",
                    visibility="public",
                    is_exported=True,
                )
            )
        declarations = list(classes.values())
        for i, record in enumerate(declarations):
            name = record["objname"].strip()
            base = record["class_name"].strip() or record["baseclass"].strip()
            stop = declarations[i + 1]["record_num"] * 1000 - 1 if i + 1 < len(declarations) else end
            symbols.append(
                self._make_symbol(
                    name=name,
                    kind="class",
                    qualified_name=f"{form_name}.{name}",
                    line_start=max(1, record["record_num"] * 1000),
                    line_end=stop,
                    signature=f"DEFINE CLASS {name}" + (f" AS {base}" if base else ""),
                    visibility="public",
                    is_exported=True,
                )
            )

        for control_path, record_num, _classloc, procs in _iter_scx_controls(records):
            for proc_idx, proc in enumerate(procs):
                proc_name = proc["name"]
                if not proc_name:
                    continue
                syn_line = record_num * 1000 + proc_idx
                qn = f"{form_name}.{control_path}.{proc_name}" if control_path else f"{form_name}.{proc_name}"
                parent_name = f"{form_name}.{control_path}" if control_path else form_name

                symbols.append(
                    self._make_symbol(
                        name=proc_name,
                        kind="method",
                        line_start=syn_line,
                        line_end=syn_line + len(proc["code"].split("\n")),
                        qualified_name=qn,
                        signature=f"{proc['type']} {proc_name}",
                        visibility="public",
                        is_exported=True,
                        parent_name=parent_name,
                    )
                )

        return symbols

    def _code_line_refs(
        self,
        stripped: str,
        line_num: int,
        scope: str | None,
        refs: list[dict],
        arrays: set[str],
    ) -> None:
        """Extract references from a single VFP code line."""
        if _RE_ARRAY_DECLARATION.match(stripped):
            arrays.update(name.casefold() for name in _RE_ARRAY_NAME.findall(stripped))

        # DO proc IN file
        m = _RE_DO_IN.match(stripped)
        if m:
            path = _static_file(m[2])
            if not path:
                return
            refs.append(
                self._make_reference(
                    target_name=m.group(1),
                    kind="call",
                    line=line_num,
                    source_name=scope,
                    import_path=path,
                )
            )
            return

        # DO FORM formname
        m = _RE_DO_FORM.match(stripped)
        if m:
            target = _static_file(m[1])
            if not target:
                return
            target = os.path.splitext(target)[0]
            refs.append(
                self._make_reference(
                    target_name=target,
                    kind="call",
                    line=line_num,
                    source_name=scope,
                )
            )
            return

        # DO filename (not DO CASE / DO WHILE)
        m = _RE_DO_FILE.match(stripped)
        if m:
            target = m.group(1)
            if target.upper() not in _DO_KEYWORDS:
                refs.append(
                    self._make_reference(
                        target_name=target,
                        kind="call",
                        line=line_num,
                        source_name=scope,
                    )
                )
                return

        m = _RE_SET_LIBRARY.match(stripped)
        if m:
            path = _static_file(m[1])
            if not path:
                return
            refs.append(
                self._make_reference(
                    target_name=os.path.splitext(os.path.basename(path.replace("\\", "/")))[0],
                    kind="import",
                    line=line_num,
                    source_name=scope,
                    import_path=path,
                )
            )
            return

        # #INCLUDE
        m = _RE_INCLUDE.match(stripped)
        if m:
            path = m.group(1).strip()
            refs.append(
                self._make_reference(
                    target_name=os.path.splitext(os.path.basename(path))[0],
                    kind="import",
                    line=line_num,
                    source_name=scope,
                    import_path=path,
                )
            )
            return

        # Preserve offsets for constructors whose arguments are literals, but
        # never treat code snippets inside those literals as executable calls.
        code = _RE_LITERAL.sub(lambda m: " " * len(m[0]), stripped)
        for cm in _RE_CREATEOBJ.finditer(stripped):
            if code[cm.start()] == " ":
                continue
            refs.append(
                self._make_reference(
                    target_name=cm.group(1),
                    kind="call",
                    line=line_num,
                    source_name=scope,
                )
            )

        # NEWOBJECT("class", "lib")
        for nm in _RE_NEWOBJ.finditer(stripped):
            if code[nm.start()] == " ":
                continue
            refs.append(
                self._make_reference(
                    target_name=nm.group(1),
                    kind="call",
                    line=line_num,
                    source_name=scope,
                    import_path=nm.group(2),
                )
            )

        # DECLARE func IN dll
        m = _RE_DECLARE.match(stripped)
        if m:
            refs.append(
                self._make_reference(
                    target_name=m.group(1),
                    kind="call",
                    line=line_num,
                    source_name=scope,
                    import_path=m.group(2).strip("'\""),
                )
            )
            return

        # Compact .AND.Check() and .NOT.Check() must not also match as
        # calls on objects named AND or NOT.
        code = _RE_DOTTED_LOGICAL.sub(r" \1 ", code)
        for fname in _function_calls(code):
            if fname.upper() not in _VFP_BUILTINS and fname.casefold() not in arrays:
                refs.append(
                    self._make_reference(
                        target_name=fname,
                        kind="call",
                        line=line_num,
                        source_name=scope,
                    )
                )

        # obj.method(args)
        for mc in _RE_METHOD_CALL.finditer(code):
            method_name = mc.group(2)
            # VFP's m. prefix can identify a memory variable, including arrays.
            if mc[1].casefold() == "m" and method_name.casefold() in arrays:
                continue
            if method_name.upper() not in _VFP_BUILTINS:
                refs.append(
                    self._make_reference(
                        target_name=method_name,
                        kind="call",
                        line=line_num,
                        source_name=scope,
                    )
                )

    def _extract_scx_references(self, source: bytes, file_path: str) -> list[dict]:
        """Extract references from VFP code inside .scx form controls."""
        records = _load_scx_records(source, file_path)
        if records is None:
            return []

        form_name = os.path.splitext(os.path.basename(file_path))[0]
        refs: list[dict] = []

        for control_path, record_num, classloc, procs in _iter_scx_controls(records):
            # Extract classloc references (class library imports) for all controls
            if classloc:
                lib_name = os.path.splitext(os.path.basename(classloc))[0]
                refs.append(
                    self._make_reference(
                        target_name=lib_name,
                        kind="import",
                        line=record_num * 1000,
                        source_name=form_name,
                        import_path=classloc,
                    )
                )

            for proc_idx, proc in enumerate(procs):
                proc_name = proc["name"]
                if not proc_name:
                    continue
                scope = f"{form_name}.{control_path}.{proc_name}" if control_path else f"{form_name}.{proc_name}"
                syn_line = record_num * 1000 + proc_idx

                arrays: set[str] = set()
                for line_offset, code_line in enumerate(proc["code"].split("\n")):
                    stripped = code_line.strip()
                    if not stripped:
                        continue
                    self._code_line_refs(stripped, syn_line + line_offset, scope, refs, arrays)

        return refs
