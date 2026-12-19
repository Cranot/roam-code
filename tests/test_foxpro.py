"""Tests for Visual FoxPro language support."""

from __future__ import annotations

import struct

from roam.languages.foxpro_lang import FoxProExtractor


def _extract_foxpro(source_text: str, file_path: str = "test.prg"):
    """Helper: run extractor with tree=None (regex-only)."""
    ext = FoxProExtractor()
    source = source_text.encode("utf-8")
    symbols = ext.extract_symbols(None, source, file_path)
    refs = ext.extract_references(None, source, file_path)
    return symbols, refs


# ── Symbol extraction ─────────────────────────────────────────────────


class TestFoxProSymbols:
    def test_function(self):
        src = """\
FUNCTION MyFunc
  LOCAL x
  x = 1
  RETURN x
ENDFUNC
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 1
        assert funcs[0]["name"] == "MyFunc"

    def test_procedure(self):
        src = """\
PROCEDURE DoWork
  ? "hello"
ENDPROC
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 1
        assert funcs[0]["name"] == "DoWork"

    def test_class_with_methods(self):
        src = """\
DEFINE CLASS MyClass AS Custom
  Name = "test"
  nCount = 0

  FUNCTION Init
    THIS.nCount = 1
  ENDFUNC

  PROCEDURE Destroy
    THIS.nCount = 0
  ENDPROC
ENDDEFINE
"""
        syms, _ = _extract_foxpro(src)
        classes = [s for s in syms if s["kind"] == "class"]
        assert len(classes) == 1
        assert classes[0]["name"] == "MyClass"

        methods = [s for s in syms if s["kind"] == "method"]
        assert len(methods) == 2
        names = {m["name"] for m in methods}
        assert names == {"Init", "Destroy"}
        # Methods should have parent_name
        for m in methods:
            assert m["parent_name"] == "MyClass"
            assert m["qualified_name"].startswith("MyClass.")

    def test_class_properties(self):
        src = """\
DEFINE CLASS Config AS Custom
  cServer = "localhost"
  nPort = 3050
  lActive = .T.
ENDDEFINE
"""
        syms, _ = _extract_foxpro(src)
        props = [s for s in syms if s["kind"] == "property"]
        assert len(props) == 3
        names = {p["name"] for p in props}
        assert names == {"cServer", "nPort", "lActive"}
        for p in props:
            assert p["parent_name"] == "Config"

    def test_define_constant(self):
        src = """\
#DEFINE MAX_ITEMS 100
#DEFINE APP_NAME "MyApp"
"""
        syms, _ = _extract_foxpro(src)
        consts = [s for s in syms if s["kind"] == "constant"]
        assert len(consts) == 2
        names = {c["name"] for c in consts}
        assert names == {"MAX_ITEMS", "APP_NAME"}

    def test_implicit_file_function(self):
        """A .prg with no FUNCTION/PROCEDURE is an implicit file function."""
        src = """\
LOCAL cName
cName = "test"
? cName
"""
        syms, _ = _extract_foxpro(src, file_path="myprog.prg")
        assert len(syms) == 1
        assert syms[0]["name"] == "myprog"
        assert syms[0]["kind"] == "function"
        assert syms[0]["line_start"] == 1

    def test_case_insensitivity(self):
        """VFP keywords are case-insensitive."""
        src = """\
function lowerfunc
  return 1
endfunc

FUNCTION UPPERFUNC
  RETURN 2
ENDFUNC

Function MixedFunc
  Return 3
EndFunc
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 3
        names = {f["name"] for f in funcs}
        assert names == {"lowerfunc", "UPPERFUNC", "MixedFunc"}

    def test_line_continuation(self):
        """Lines ending with ; are joined."""
        src = """\
FUNCTION ;
  LongName
  RETURN 1
ENDFUNC
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 1
        assert funcs[0]["name"] == "LongName"

    def test_comments_stripped(self):
        """Comments should not produce symbols."""
        src = """\
* This is a comment
*!* This is disabled code
*!* FUNCTION ShouldNotExist
*!* ENDFUNC
*!*
FUNCTION RealFunc  && this is an inline comment
  RETURN 1
ENDFUNC
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 1
        assert funcs[0]["name"] == "RealFunc"

    def test_multiple_functions_implicit_end(self):
        """When a new FUNCTION starts, close the previous one implicitly."""
        src = """\
FUNCTION First
  RETURN 1

FUNCTION Second
  RETURN 2
"""
        syms, _ = _extract_foxpro(src)
        funcs = [s for s in syms if s["kind"] == "function"]
        assert len(funcs) == 2
        assert funcs[0]["name"] == "First"
        assert funcs[1]["name"] == "Second"
        # First should end before Second starts
        assert funcs[0]["line_end"] < funcs[1]["line_start"]


# ── Reference extraction ──────────────────────────────────────────────


class TestFoxProReferences:
    def test_do_filename(self):
        src = """\
FUNCTION Main
  DO backup
  DO cleanup WITH "test"
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "backup" in targets
        assert "cleanup" in targets

    def test_do_excluded_keywords(self):
        """DO CASE, DO WHILE should NOT produce call refs."""
        src = """\
FUNCTION Test
  DO CASE
  CASE x = 1
  ENDCASE
  DO WHILE .T.
  ENDDO
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "CASE" not in targets
        assert "WHILE" not in targets

    def test_do_in(self):
        src = """\
FUNCTION Main
  DO MyProc IN mylib.prg
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        assert len(calls) == 1
        assert calls[0]["target_name"] == "MyProc"
        assert calls[0]["import_path"] == "mylib.prg"

    def test_set_procedure(self):
        src = """\
SET PROCEDURE TO utils.prg
"""
        _, refs = _extract_foxpro(src)
        imports = [r for r in refs if r["kind"] == "import"]
        assert len(imports) == 1
        assert imports[0]["target_name"] == "utils"
        assert imports[0]["import_path"] == "utils.prg"

    def test_set_classlib(self):
        src = """\
SET CLASSLIB TO mylibs.vcx
"""
        _, refs = _extract_foxpro(src)
        imports = [r for r in refs if r["kind"] == "import"]
        assert len(imports) == 1
        assert imports[0]["target_name"] == "mylibs"

    def test_include(self):
        src = """\
#INCLUDE "foxpro.h"
"""
        _, refs = _extract_foxpro(src)
        imports = [r for r in refs if r["kind"] == "import"]
        assert len(imports) == 1
        assert imports[0]["target_name"] == "foxpro"
        assert imports[0]["import_path"] == "foxpro.h"

    def test_createobject(self):
        src = """\
FUNCTION Test
  LOCAL oObj
  oObj = CREATEOBJECT("MyClass")
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "MyClass" in targets

    def test_newobject(self):
        src = """\
FUNCTION Test
  LOCAL oObj
  oObj = NEWOBJECT("MyClass", "mylib.vcx")
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        assert any(r["target_name"] == "MyClass" and r["import_path"] == "mylib.vcx" for r in calls)

    def test_inheritance(self):
        src = """\
DEFINE CLASS Child AS ParentClass
ENDDEFINE
"""
        _, refs = _extract_foxpro(src)
        inherits = [r for r in refs if r["kind"] == "inherits"]
        assert len(inherits) == 1
        assert inherits[0]["target_name"] == "ParentClass"
        assert inherits[0]["source_name"] == "Child"

    def test_inheritance_skip_builtins(self):
        """Inheriting from Custom/Session/Form should NOT produce inherits ref."""
        src = """\
DEFINE CLASS Foo AS Custom
ENDDEFINE
DEFINE CLASS Bar AS Session
ENDDEFINE
"""
        _, refs = _extract_foxpro(src)
        inherits = [r for r in refs if r["kind"] == "inherits"]
        assert len(inherits) == 0

    def test_declare_in(self):
        src = """\
DECLARE INTEGER GetTickCount IN kernel32
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        assert len(calls) == 1
        assert calls[0]["target_name"] == "GetTickCount"
        assert calls[0]["import_path"] == "kernel32"

    def test_scope_tracking(self):
        """References should track their enclosing scope."""
        src = """\
DEFINE CLASS Worker AS Custom
  FUNCTION DoWork
    DO helper
  ENDFUNC
ENDDEFINE
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        assert len(calls) == 1
        assert calls[0]["source_name"] == "Worker.DoWork"

    def test_expression_call(self):
        """=funcname() should produce a call reference."""
        src = """\
FUNCTION Main
  =MyCustomFunc("test")
  =_ms("message", 0, "title")
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "MyCustomFunc" in targets
        assert "_ms" in targets

    def test_expression_call_skips_builtins(self):
        """VFP built-in functions should not produce call refs."""
        src = """\
FUNCTION Test
  =MESSAGEBOX("hello", 0, "title")
  =FCLOSE(handle)
  =STRTOFILE(data, "file.txt")
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "MESSAGEBOX" not in targets
        assert "FCLOSE" not in targets
        assert "STRTOFILE" not in targets

    def test_this_method_call(self):
        """THIS.method() should produce a call reference."""
        src = """\
DEFINE CLASS Worker AS Custom
  FUNCTION Init
    THIS.Setup()
    THIS.LoadData()
  ENDFUNC
ENDDEFINE
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "Setup" in targets
        assert "LoadData" in targets

    def test_object_method_call(self):
        """obj.method() should produce a call reference."""
        src = """\
FUNCTION Test
  LOCAL oObj
  oObj = CREATEOBJECT("MyClass")
  oObj.Execute()
  oObj.Process("data")
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "MyClass" in targets  # from CREATEOBJECT
        assert "Execute" in targets
        assert "Process" in targets


# ── Encoding detection ────────────────────────────────────────────────


class TestFoxProEncoding:
    def test_utf8(self):
        """UTF-8 source should decode correctly."""
        src = "FUNCTION Hello\n  RETURN 1\nENDFUNC\n"
        syms, _ = _extract_foxpro(src)
        assert len(syms) == 1
        assert syms[0]["name"] == "Hello"

    def test_latin1_bytes(self):
        """Latin-1 encoded source should decode correctly."""
        # German umlauts in Latin-1 (not valid UTF-8)
        src_bytes = "FUNCTION Über\n  RETURN 1\nENDFUNC\n".encode("latin-1")
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, src_bytes, "test.prg")
        assert len(syms) == 1

    def test_cp1253_greek(self):
        """Windows-1253 (Greek) encoded source should decode correctly."""
        # Greek text in Windows-1253
        src_bytes = "FUNCTION main\n  cName = 'Ελληνικά'\n  RETURN 1\nENDFUNC\n".encode("cp1253")
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, src_bytes, "test.prg")
        assert len(syms) == 1
        assert syms[0]["name"] == "main"

    def test_utf8_bom(self):
        """UTF-8 with BOM should work."""
        src_bytes = b"\xef\xbb\xbf" + "FUNCTION Hello\n  RETURN 1\nENDFUNC\n".encode("utf-8")
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, src_bytes, "test.prg")
        assert len(syms) == 1
        assert syms[0]["name"] == "Hello"

    def test_empty_source(self):
        """Empty source should not crash — produces implicit file function."""
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, b"", "test.prg")
        # Empty .prg still becomes an implicit file function (VFP behavior)
        assert len(syms) <= 1


# ── Case-insensitive resolution ──────────────────────────────────────


class TestFoxProCaseInsensitiveResolution:
    def test_case_insensitive_cross_file_edge(self, tmp_path):
        """DO BACKUP (uppercase) should resolve to FUNCTION backup (lowercase)."""
        # W478-followup: migrated from tempfile.mkdtemp + ignore_errors=True to
        # tmp_path so Windows handle-lock errors surface instead of silently
        # masking SQLite-handle leaks (Pattern-2 silent-swallow family).
        import subprocess

        tmpdir = str(tmp_path)
        subprocess.run(["git", "init"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmpdir, capture_output=True)

        # caller.prg uses uppercase: DO BACKUP
        (tmp_path / "caller.prg").write_text("FUNCTION Main\n  DO BACKUP\nENDFUNC\n", encoding="utf-8")

        # target.prg defines lowercase: FUNCTION backup
        (tmp_path / "target.prg").write_text("FUNCTION backup\n  RETURN .T.\nENDFUNC\n", encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=tmpdir, capture_output=True)

        from roam.index.indexer import Indexer

        indexer = Indexer(project_root=tmp_path)
        indexer.run(force=True)

        from roam.db.connection import open_db

        with open_db(project_root=tmp_path, readonly=True) as conn:
            edges = conn.execute("SELECT * FROM edges WHERE kind = 'call'").fetchall()
            # The case-insensitive fallback should resolve DO BACKUP -> backup
            assert len(edges) >= 1, "Case-insensitive DO BACKUP should resolve to FUNCTION backup"


# ── Integration test ──────────────────────────────────────────────────


class TestFoxProIntegration:
    def test_pipeline_integration(self, tmp_path):
        """Test that FoxPro files pass through the indexing pipeline."""
        # W478-followup: migrated to tmp_path; no DB handles here so the
        # original ignore_errors=False was already correct, but standardize
        # on the fixture for consistency with the rest of the file.
        from roam.index.parser import REGEX_ONLY_LANGUAGES, parse_file
        from roam.languages.registry import get_extractor

        assert "foxpro" in REGEX_ONLY_LANGUAGES

        prg = tmp_path / "test.prg"
        prg.write_text("FUNCTION Hello\n  RETURN 1\nENDFUNC\n", encoding="utf-8")

        tree, source, lang = parse_file(prg, "foxpro")
        assert tree is None  # No tree-sitter tree
        assert source is not None  # Source bytes available
        assert lang == "foxpro"

        extractor = get_extractor("foxpro")
        assert extractor is not None
        assert extractor.language_name == "foxpro"

        from roam.index.symbols import extract_references, extract_symbols

        syms = extract_symbols(tree, source, "test.prg", extractor)
        assert len(syms) == 1
        assert syms[0]["name"] == "Hello"

        refs = extract_references(tree, source, "test.prg", extractor)
        assert isinstance(refs, list)

    def test_full_index_with_prg_files(self, tmp_path):
        """Integration test: create a temp project with .prg files, run index."""
        # W478-followup: migrated from tempfile.mkdtemp + ignore_errors=True to
        # tmp_path so Windows handle-lock errors surface instead of silently
        # masking SQLite-handle leaks (Pattern-2 silent-swallow family).
        import subprocess

        tmpdir = str(tmp_path)
        subprocess.run(["git", "init"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmpdir, capture_output=True)

        # Create .prg files
        (tmp_path / "main.prg").write_text("SET PROCEDURE TO utils.prg\nDO backup\n", encoding="utf-8")
        (tmp_path / "utils.prg").write_text("FUNCTION backup\n  RETURN .T.\nENDFUNC\n", encoding="utf-8")

        # Add files to git
        subprocess.run(["git", "add", "."], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=tmpdir, capture_output=True)

        # Run indexer
        from roam.index.indexer import Indexer

        indexer = Indexer(project_root=tmp_path)
        indexer.run(force=True)

        # Verify results
        from roam.db.connection import open_db

        with open_db(project_root=tmp_path, readonly=True) as conn:
            files = conn.execute("SELECT * FROM files WHERE language = 'foxpro'").fetchall()
            assert len(files) == 2

            syms = conn.execute("SELECT * FROM symbols").fetchall()
            sym_names = {s["name"] for s in syms}
            assert "backup" in sym_names
            # main.prg has no FUNCTION so it should be implicit
            assert "main" in sym_names

            # Check edges: main -> utils (via SET PROCEDURE or DO backup)
            edges = conn.execute("SELECT * FROM edges").fetchall()
            assert len(edges) >= 1  # At least one cross-file edge


# ── SCX/SCT synthetic binary builder ─────────────────────────────────


class _FPTBuilder:
    """Builds a minimal FPT (memo) file for testing."""

    def __init__(self, block_size: int = 64):
        self.block_size = block_size
        self.header_blocks = 512 // block_size
        self.next_block = self.header_blocks
        self.data = bytearray(512)
        # Write block_size to header
        struct.pack_into(">H", self.data, 6, block_size)

    def add_memo(self, text: str) -> int:
        """Add a text memo and return its block number. Returns 0 for empty."""
        if not text:
            return 0
        encoded = text.encode("cp1253", errors="replace")
        block_num = self.next_block
        # Memo block: type (4B) + length (4B) + data
        memo_header = struct.pack(">II", 1, len(encoded))
        block_data = memo_header + encoded
        # Pad to block boundary
        padded_len = ((len(block_data) + self.block_size - 1) // self.block_size) * self.block_size
        block_data = block_data.ljust(padded_len, b"\x00")
        self.data.extend(block_data)
        self.next_block += padded_len // self.block_size
        return block_num

    def build(self) -> bytes:
        struct.pack_into(">I", self.data, 0, self.next_block)
        return bytes(self.data)


def _build_synthetic_scx_sct(controls: list[dict]) -> tuple[bytes, bytes]:
    """Build minimal binary .scx (DBF) + .sct (FPT) from control dicts.

    Each control dict can have:
        platform, uniqueid, objname, parent, class_name, classloc,
        baseclass, methods, properties, protected, deleted (bool)
    """
    fpt = _FPTBuilder()

    # Field definitions: (name, type, size)
    field_defs = [
        ("PLATFORM", "C", 8),
        ("UNIQUEID", "C", 10),
        ("CLASS", "M", 4),
        ("CLASSLOC", "M", 4),
        ("BASECLASS", "M", 4),
        ("OBJNAME", "M", 4),
        ("PARENT", "M", 4),
        ("PROPERTIES", "M", 4),
        ("PROTECTED", "M", 4),
        ("METHODS", "M", 4),
        ("OBJCODE", "M", 4),
    ]

    # Compute field displacements (offset 1 = after deletion flag byte)
    displacement = 1
    field_info = []
    for name, ftype, size in field_defs:
        field_info.append((name, ftype, displacement, size))
        displacement += size
    record_size = displacement

    # Build field descriptors (32 bytes each)
    field_descriptors = bytearray()
    for name, ftype, disp, size in field_info:
        fd = bytearray(32)
        fd[0:11] = name.encode("ascii")[:11].ljust(11, b"\x00")
        fd[11] = ord(ftype)
        struct.pack_into("<I", fd, 12, disp)
        fd[16] = size
        field_descriptors.extend(fd)
    field_descriptors.append(0x0D)  # Terminator

    header_size = 32 + len(field_descriptors)

    # DBF header (32 bytes)
    dbf_header = bytearray(32)
    dbf_header[0] = 0x30  # VFP version
    struct.pack_into("<I", dbf_header, 4, len(controls))
    struct.pack_into("<H", dbf_header, 8, header_size)
    struct.pack_into("<H", dbf_header, 10, record_size)

    # Build records
    record_bytes = bytearray()
    # Map from control dict key -> displacement for memo fields
    memo_map = {
        "class_name": 19,
        "classloc": 23,
        "baseclass": 27,
        "objname": 31,
        "parent": 35,
        "properties": 39,
        "protected": 43,
        "methods": 47,
    }

    for ctrl in controls:
        rec = bytearray(record_size)
        rec[0] = ord("*") if ctrl.get("deleted", False) else ord(" ")

        # Character fields
        platform = ctrl.get("platform", "WINDOWS").encode("ascii")[:8].ljust(8, b" ")
        uniqueid = ctrl.get("uniqueid", "").encode("ascii")[:10].ljust(10, b" ")
        rec[1:9] = platform
        rec[9:19] = uniqueid

        # Memo fields
        for key, offset in memo_map.items():
            text = ctrl.get(key, "")
            block_num = fpt.add_memo(text) if text else 0
            struct.pack_into("<I", rec, offset, block_num)

        # OBJCODE is always 0 (no compiled p-code in tests)
        struct.pack_into("<I", rec, 51, 0)
        record_bytes.extend(rec)

    scx_bytes = bytes(dbf_header) + bytes(field_descriptors) + bytes(record_bytes)
    sct_bytes = fpt.build()
    return scx_bytes, sct_bytes


def _pack_for_extractor(scx_bytes: bytes, sct_bytes: bytes) -> bytes:
    """Wrap SCX+SCT in the length-prefixed format expected by the extractor."""
    return struct.pack(">I", len(scx_bytes)) + scx_bytes + sct_bytes


# ── DO FORM reference tests ──────────────────────────────────────────


class TestDoFormReference:
    def test_do_form_produces_call(self):
        """DO FORM myform should produce a call reference to 'myform'."""
        src = """\
FUNCTION Main
  DO FORM myform
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "myform" in targets

    def test_do_form_strips_extension(self):
        """DO FORM myform.scx should strip .scx and target 'myform'."""
        src = """\
FUNCTION Main
  DO FORM myform.scx
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "myform" in targets
        assert "myform.scx" not in targets

    def test_do_form_quoted_path(self):
        """DO FORM 'subdir/myform' should strip path and extension."""
        src = """\
FUNCTION Main
  DO FORM 'subdir/myform.scx'
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "subdir/myform" in targets

    def test_do_case_while_still_excluded(self):
        """DO CASE and DO WHILE should still not produce call references."""
        src = """\
FUNCTION Test
  DO CASE
  CASE x = 1
  ENDCASE
  DO WHILE .T.
  ENDDO
  DO FORM myform
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "CASE" not in targets
        assert "WHILE" not in targets
        assert "myform" in targets  # DO FORM now works

    def test_do_form_case_insensitive(self):
        """do form, Do Form, DO FORM should all work."""
        src = """\
FUNCTION Main
  do form formA
  Do Form formB
  DO FORM formC
ENDFUNC
"""
        _, refs = _extract_foxpro(src)
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "formA" in targets
        assert "formB" in targets
        assert "formC" in targets


# ── SCX parsing tests ────────────────────────────────────────────────


class TestSCXParsing:
    def test_form_symbol(self):
        """A basic SCX form should produce a class symbol named after the file."""
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "myform.scx")
        classes = [s for s in syms if s["kind"] == "class"]
        assert len(classes) == 1
        assert classes[0]["name"] == "myform"

    def test_method_extraction(self):
        """Methods in controls should be extracted as method symbols."""
        methods = "PROCEDURE Init\n  THIS.Caption = 'Hello'\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {
                    "platform": "WINDOWS",
                    "objname": "MyForm",
                    "baseclass": "form",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "myform.scx")
        meths = [s for s in syms if s["kind"] == "method"]
        assert len(meths) == 1
        assert meths[0]["name"] == "Init"

    def test_qualified_names(self):
        """Method symbols should have FormName.Control.MethodName qualified names."""
        methods = "PROCEDURE Click\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdSave",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "testform.scx")
        meths = [s for s in syms if s["kind"] == "method"]
        assert len(meths) == 1
        assert meths[0]["qualified_name"] == "testform.MyForm.cmdSave.Click"
        assert meths[0]["parent_name"] == "testform.MyForm.cmdSave"

    def test_comment_record_skipped(self):
        """Records with platform='COMMENT' should be skipped."""
        methods = "PROCEDURE Init\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "COMMENT", "objname": "Header", "methods": methods},
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "test.scx")
        # Should only have the form class symbol, no methods from COMMENT record
        meths = [s for s in syms if s["kind"] == "method"]
        assert len(meths) == 0

    def test_deleted_record_skipped(self):
        """Deleted records (deletion flag = '*') should be skipped."""
        methods = "PROCEDURE Init\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {
                    "platform": "WINDOWS",
                    "objname": "OldCtrl",
                    "baseclass": "textbox",
                    "methods": methods,
                    "deleted": True,
                },
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "test.scx")
        meths = [s for s in syms if s["kind"] == "method"]
        assert len(meths) == 0

    def test_missing_sct_graceful_degradation(self):
        """If .sct is missing (empty), form symbol should still be created."""
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
            ]
        )
        # Pack with empty sct to simulate missing companion file
        packed = struct.pack(">I", len(scx)) + scx  # No sct bytes
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "test.scx")
        # Should still have the form class symbol
        classes = [s for s in syms if s["kind"] == "class"]
        assert len(classes) == 1
        assert classes[0]["name"] == "test"

    def test_multiple_controls_with_methods(self):
        """Multiple controls each with methods should all be extracted."""
        methods1 = "PROCEDURE Click\n  DO backup\nENDPROC\n"
        methods2 = "PROCEDURE Init\n  THIS.Value = 0\nENDPROC\nPROCEDURE Destroy\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdSave",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods1,
                },
                {
                    "platform": "WINDOWS",
                    "objname": "txtAmount",
                    "parent": "MyForm",
                    "baseclass": "textbox",
                    "methods": methods2,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "test.scx")
        meths = [s for s in syms if s["kind"] == "method"]
        names = {m["name"] for m in meths}
        assert names == {"Click", "Init", "Destroy"}

    def test_synthetic_line_numbers(self):
        """Synthetic line numbers should be record_num * 1000 + proc_idx."""
        methods = "PROCEDURE Init\n  RETURN\nENDPROC\nPROCEDURE Click\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "btn",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "test.scx")
        meths = sorted([s for s in syms if s["kind"] == "method"], key=lambda s: s["line_start"])
        # Record 1 (second record, idx 1): methods at line 1000+0, 1000+1
        assert meths[0]["name"] == "Init"
        assert meths[0]["line_start"] == 1000  # record_num=1, proc_idx=0
        assert meths[1]["name"] == "Click"
        assert meths[1]["line_start"] == 1001  # record_num=1, proc_idx=1


# ── SCX reference extraction tests ───────────────────────────────────


class TestSCXReferences:
    def test_do_in_scx_methods(self):
        """DO filename inside SCX methods should produce call references."""
        methods = "PROCEDURE Click\n  DO backup\n  DO cleanup WITH 'test'\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdSave",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        refs = ext.extract_references(None, packed, "test.scx")
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "backup" in targets
        assert "cleanup" in targets

    def test_do_form_in_scx_methods(self):
        """DO FORM inside SCX methods should produce call references."""
        methods = "PROCEDURE Click\n  DO FORM otherform\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdOpen",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        refs = ext.extract_references(None, packed, "test.scx")
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "otherform" in targets

    def test_createobject_in_scx(self):
        """CREATEOBJECT inside SCX methods should produce call references."""
        methods = 'PROCEDURE Init\n  oHelper = CREATEOBJECT("MyHelper")\nENDPROC\n'
        scx, sct = _build_synthetic_scx_sct(
            [
                {
                    "platform": "WINDOWS",
                    "objname": "MyForm",
                    "baseclass": "form",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        refs = ext.extract_references(None, packed, "test.scx")
        calls = [r for r in refs if r["kind"] == "call"]
        targets = {r["target_name"] for r in calls}
        assert "MyHelper" in targets

    def test_classloc_import(self):
        """Controls with classloc should produce import references."""
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "oGrid",
                    "parent": "MyForm",
                    "baseclass": "grid",
                    "classloc": "mylibs.vcx",
                    "class_name": "CustomGrid",
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        refs = ext.extract_references(None, packed, "test.scx")
        imports = [r for r in refs if r["kind"] == "import"]
        assert any(r["target_name"] == "mylibs" and r["import_path"] == "mylibs.vcx" for r in imports)

    def test_scope_in_scx_references(self):
        """References inside SCX methods should have correct scope."""
        methods = "PROCEDURE Click\n  DO helper\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdRun",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        packed = _pack_for_extractor(scx, sct)
        ext = FoxProExtractor()
        refs = ext.extract_references(None, packed, "test.scx")
        calls = [r for r in refs if r["kind"] == "call" and r["target_name"] == "helper"]
        assert len(calls) == 1
        assert calls[0]["source_name"] == "test.MyForm.cmdRun.Click"


# ── SCX integration tests ────────────────────────────────────────────


class TestFoxProLogicalStatements:
    def test_menu_uses_program_extractor(self):
        from roam.languages.registry import get_language_for_file

        assert get_language_for_file("menu.MPR") == "foxpro"
        assert ".mpr" in FoxProExtractor().file_extensions
        syms, refs = _extract_foxpro("DO BuildMenu\n", "menu.MPR")
        assert [s["name"] for s in syms] == ["menu"]
        assert [r["target_name"] for r in refs] == ["BuildMenu"]

    def test_exact_program_paths_reach_the_cli(self, project_factory, cli_runner):
        import json

        from tests.conftest import invoke_cli

        project = project_factory(
            {
                "ui/menu.MPR": "DO StartForm\nPROCEDURE RefreshView\nDO Repaint\nENDPROC\n",
                "lib/helpers.prg": "PROCEDURE StartForm\nENDPROC\nPROCEDURE Repaint\nENDPROC\n",
            }
        )
        for target, caller in [("StartForm", "menu"), ("Repaint", "RefreshView")]:
            out = invoke_cli(cli_runner, ["uses", f"lib/helpers.prg:{target}"], cwd=project, json_mode=True)
            assert out.exit_code == 0, out.stdout
            data = json.loads(out.stdout)
            assert data["summary"]["total_consumers"] == 1
            assert caller in str(data["consumers"])
        for name in ("ui/menu.MPR:StartForm", "missing.prg:StartForm", "lib/helpers.prg:Start"):
            out = invoke_cli(cli_runner, ["uses", name], cwd=project, json_mode=True)
            assert out.exit_code != 0
            data = json.loads(out.stdout)
            assert data["resolution"] == "unresolved"
            assert data["summary"]["partial_success"] is True
            assert data["consumers"] == {}

    def test_program_entry_remains_a_caller_before_its_first_helper(self):
        syms, refs = _extract_foxpro(
            "#DEFINE FLAG 1\nDO ImportData\nRETURN\nPROCEDURE RefreshView\nDO Repaint\nENDPROC\n",
            "batch.prg",
        )
        assert {(s["name"], s["line_start"], s["line_end"]) for s in syms} == {
            ("batch", 1, 3),
            ("RefreshView", 4, 6),
            ("FLAG", 1, 1),
        }
        assert [(r["source_name"], r["target_name"]) for r in refs] == [
            ("batch", "ImportData"),
            ("RefreshView", "Repaint"),
        ]
        library, _ = _extract_foxpro("* just definitions\n#DEFINE FLAG 1\nPROCEDURE RefreshView\nENDPROC\n")
        assert {s["name"] for s in library} == {"FLAG", "RefreshView"}

    def test_dynamic_targets_do_not_turn_into_literal_filenames(self):
        _, refs = _extract_foxpro(
            "FUNCTION Run\n"
            "DO FORM (screenName)\n"
            "DO FORM &screenName\n"
            "SET PROCEDURE TO (libraryName)\n"
            "SET CLASSLIB TO &classes\n"
            "DO FORM 'my forms/wizard.scx'\n"
            "DO FORM dialog.scx WITH values\n"
            "ENDFUNC\n"
        )
        assert [r["target_name"] for r in refs] == ["my forms/wizard", "dialog"]

    def test_computed_library_and_subscript_are_not_literal_calls(self):
        _, refs = _extract_foxpro(
            "FUNCTION Run\n"
            "SET PROCEDURE TO sys(16) ADDITIVE\n"
            "SET PROCEDURE TO 'lib/shared (old).prg' ADDITIVE\n"
            "LOCAL ARRAY rates(4)\n"
            "old = m.rates(1)\n"
            "new = calculator.Rates(1)\n"
            "ENDFUNC\n"
        )
        assert [(r["kind"], r["target_name"]) for r in refs] == [("import", "shared (old)"), ("call", "Rates")]

    def test_multiplication_after_continuation_does_not_consume_the_next_line(self):
        syms, refs = _extract_foxpro(
            "FUNCTION Price\nRETURN unitPrice ;\n   * qty\nENDFUNC\n\nPROCEDURE Ship\nDO SendBox\nENDPROC"
        )
        assert [(s["name"], s["line_end"]) for s in syms] == [("Price", 4), ("Ship", 8)]
        assert [(r["source_name"], r["target_name"]) for r in refs] == [("Ship", "SendBox")]

    def test_editor_comment_does_not_hide_the_next_routine(self):
        syms, refs = _extract_foxpro(
            "FUNCTION First\n*!* DO Disabled\nDO Visible\nENDFUNC\nPROCEDURE Second\nDO FinalStep\nENDPROC\n"
        )
        assert [(s["name"], s["line_start"], s["line_end"]) for s in syms] == [
            ("First", 1, 4),
            ("Second", 5, 7),
        ]
        assert [(r["source_name"], r["target_name"], r["line"]) for r in refs] == [
            ("First", "Visible", 3),
            ("Second", "FinalStep", 6),
        ]

    def test_continue_code_or_comment_according_to_the_semicolon(self):
        syms, refs = _extract_foxpro(
            "PROCEDURE ; && name on next line\r\n"
            "    RunBatch\r\n"
            "* disabled ;\r\n"
            "    DO NotActive\r\n"
            "NOTE\tignored ;\r\n"
            "    DO AlsoIgnored\r\n"
            "DO Active && comment ;\r\n"
            "    DO StillIgnored\r\n"
            "DO ; && real call\r\n"
            "    Finished\r\n"
            "ENDPROC"
        )
        assert [(s["name"], s["line_start"], s["line_end"]) for s in syms] == [("RunBatch", 1, 11)]
        assert [(r["source_name"], r["target_name"], r["line"]) for r in refs] == [
            ("RunBatch", "Active", 7),
            ("RunBatch", "Finished", 9),
        ]

    def test_text_and_strings_cannot_invent_routines_or_calls(self):
        syms, refs = _extract_foxpro(
            "FUNCTION Render\n"
            "TEXT TO snippet NOSHOW\n"
            "PROCEDURE NeverRun\n"
            "DO Example\n"
            "ENDPROC\n"
            "ENDTEXT\n"
            "message = [a.Fake()] + 'b.Skip()' + \"CREATEOBJECT('Nope')\"\n"
            'item = CREATEOBJECT("Actual") && item.Skip()\n'
            "THIS.ShowPreview()\n"
            "ENDFUNC\n"
        )
        assert [(s["name"], s["line_end"]) for s in syms] == [("Render", 10)]
        assert [(r["source_name"], r["target_name"]) for r in refs] == [
            ("Render", "Actual"),
            ("Render", "ShowPreview"),
        ]

    def test_function_position_in_expressions_with_array_and_builtin_controls(self):
        _, refs = _extract_foxpro(
            "FUNCTION Reprice\n"
            "LOCAL ARRAY rates(4)\n"
            "DIMENSION slots[2]\n"
            "value = rates(1)\n"
            "value = slots(1)\n"
            "value = round(0.125, 2)\n"
            "value = NetOfTax(cost)\n"
            "IF CanCommit(value)\n"
            "  RETURN FinalValue(value)\n"
            "ENDIF\n"
            "RETURN .F.\n"
            "ENDFUNC\n"
            "FUNCTION Another\n"
            "RETURN Rates(1)\n"
            "ENDFUNC\n"
        )
        assert [(r["source_name"], r["target_name"], r["line"]) for r in refs] == [
            ("Reprice", "NetOfTax", 7),
            ("Reprice", "CanCommit", 8),
            ("Reprice", "FinalValue", 9),
            ("Another", "Rates", 14),
        ]

    def test_guarded_and_standalone_calls_exclude_subscripts_and_sql(self):
        _, refs = _extract_foxpro(
            "FUNCTION Run\n"
            "LOCAL ARRAY slots(4)\n"
            'IF !(Acquire("first") .AND. ;\n'
            '    Acquire("second")) OR !CanRetry() && .OR. Hidden()\n'
            "ReleaseAll()\n"
            "ENDIF\n"
            "ok = .NOT.IsBusy() .OR.(CanWrite() AND !EMPTY(label))\n"
            "IF .T..AND.Ready() .OR. slots(1) .OR. m.slots(2)\n"
            '    message = "Literal() OR Fake()"\n'
            "ENDIF\n"
            "slots(1) = ROUND(2, 0)\n"
            "slots(2)\n"
            "DO (dynamicName)\n"
            "INSERT INTO inventory (label) VALUES (label)\n"
            "SELECT SUM(price) FROM inventory WHERE label IN (SELECT id FROM old)\n"
            "IF NOT (flag)\n"
            "externalArray(1) = ROUND(2, 0)\n"
            "ERASE(fileName)\n"
            "AEVENTS(events, 0)\n"
            "AddProperty(obj, 'Id', 1)\n"
            "ok = !SQLEXEC(connection, statement)\n"
            "ENDIF\n"
            "RETURN Existing()\n"
            "ENDFUNC\n"
        )
        assert [(r["source_name"], r["target_name"], r["line"]) for r in refs] == [
            ("Run", "Acquire", 3),
            ("Run", "Acquire", 3),
            ("Run", "CanRetry", 3),
            ("Run", "ReleaseAll", 5),
            ("Run", "IsBusy", 7),
            ("Run", "CanWrite", 7),
            ("Run", "Ready", 8),
            ("Run", "Existing", 23),
        ]

    def test_guarded_and_standalone_form_callers_reach_uses(self, tmp_path, cli_runner):
        import json

        from tests.conftest import git_init, index_in_process, invoke_cli

        methods = (
            "PROCEDURE Init\n"
            'IF !Prepare() .OR. !Acquire("data")\n'
            "ReleaseAll()\n"
            "ENDIF\n"
            "ENDPROC\n"
            "PROCEDURE Click\n"
            '* Acquire("inactive")\n'
            'message = "ReleaseAll()"\n'
            "ENDPROC\n"
        )
        table, memo = _build_synthetic_scx_sct([{"objname": "Panel"}, {"objname": "Button", "methods": methods}])
        (tmp_path / "demo.scx").write_bytes(table)
        (tmp_path / "demo.sct").write_bytes(memo)
        (tmp_path / "helpers.prg").write_text("FUNCTION Acquire\nENDFUNC\nPROCEDURE ReleaseAll\nENDPROC\n")
        git_init(tmp_path)
        output, rc = index_in_process(tmp_path)
        assert rc == 0, output
        for target in ("Acquire", "ReleaseAll"):
            out = invoke_cli(cli_runner, ["uses", f"helpers.prg:{target}"], cwd=tmp_path, json_mode=True)
            assert out.exit_code == 0, out.stdout
            data = json.loads(out.stdout)
            assert data["summary"]["total_consumers"] == 1
            assert data["summary"]["partial_success"] is False
            assert [r["qualified_name"] for r in data["consumers"]["call"]] == ["demo.Button.Init"]

    def test_abbreviated_routines_and_cr_line_endings(self):
        syms, refs = _extract_foxpro("PROC Save\rDO Persist\rENDPROC\rFUNC Read\rRETURN FetchRow()\rENDFUNC")
        assert [(s["name"], s["signature"], s["line_end"]) for s in syms] == [
            ("Save", "PROCEDURE Save", 3),
            ("Read", "FUNCTION Read", 6),
        ]
        assert [(r["source_name"], r["target_name"]) for r in refs] == [
            ("Save", "Persist"),
            ("Read", "FetchRow"),
        ]

    def test_form_methods_share_program_comment_and_text_rules(self):
        methods = (
            "PROCEDURE\tInit && startup\n"
            "*!* ignored THIS.Hidden()\n"
            "DO ; && continue\n"
            "  Setup\n"
            "TEXT TO textValue\n"
            "PROCEDURE Imaginary\n"
            "DO Example\n"
            "ENDTEXT\n"
            "ENDPROC\n"
            "PROCEDURE Click\n"
            "RETURN IsReady()\n"
            "ENDPROC"
        )
        packed = _pack_for_extractor(*_build_synthetic_scx_sct([{"objname": "Panel", "methods": methods}]))
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, packed, "main.scx")
        assert [s["qualified_name"] for s in syms if s["kind"] == "method"] == [
            "main.Panel.Init",
            "main.Panel.Click",
        ]
        refs = ext.extract_references(None, packed, "main.scx")
        assert [(r["source_name"], r["target_name"]) for r in refs] == [
            ("main.Panel.Init", "Setup"),
            ("main.Panel.Click", "IsReady"),
        ]


class TestFoxProMethodIndex:
    def test_exact_memo_bytes_preserve_control_and_synthetic_line(self):
        from roam.languages.foxpro_lang import FoxProMethodIndex

        first = "PROCEDURE Init\r\nTEXT\rPROCEDURE Fake\nENDTEXT\rENDPROC\n"
        second = "  PROCEDURE Click\r\nRETURN ;\r\n  42 && comment\rENDPROC\r\n"
        table, memo = _build_synthetic_scx_sct(
            [
                {"objname": "Gone", "methods": second, "deleted": True},
                {"objname": "Notes", "methods": second, "platform": "COMMENT"},
                {"objname": "Button", "parent": "Panel", "methods": first + second},
                {"objname": "Other", "methods": "PROCEDURE Click\nRETURN 1"},
            ]
        )
        index = FoxProMethodIndex(_pack_for_extractor(table, memo), "ui.panel.SCX")
        raw = second.encode("ascii")
        a = memo.rindex(raw)
        b = a + len(raw)
        method = index.locate(a, b)
        assert method is not None and method == index.by_name("ui.panel.Panel.Button.Click")
        assert (method.memo_byte_start, method.memo_byte_end_exclusive) == (a, b)
        assert (method.record_index, method.procedure_index, method.synthetic_line) == (2, 1, 2001)
        assert index.locate(a + 1, b - 1) == method
        assert index.locate(b - 1, b) == method
        assert index.locate(memo.index(raw), memo.index(raw) + 1) is None
        assert index.by_name("Click") is None
        assert index.by_name("ui.panel.Panel.Button.Fake") is None
        assert index.by_name("ui.panel.Other.Click").memo_byte_end_exclusive == memo.index(b"RETURN 1") + 8
        for start, end in [(a - 1, a + 1), (a, b + 1), (-1, b), (a, a), (b, a), (b, b + 1)]:
            assert index.locate(start, end) is None

    def test_byte_offsets_for_multibyte_text_and_implicit_procedure_end(self):
        from roam.languages.foxpro_lang import FoxProMethodIndex

        first = "* α😀\r\nPROCEDURE One\nRETURN 0\r"
        last = "FUNCTION Two\r\nRETURN 2\nENDFUNC"
        placeholder = "X" * 256
        table, memo = _build_synthetic_scx_sct([{"objname": "Panel", "methods": placeholder}])
        a = memo.index(placeholder.encode("ascii"))
        for encoding in ("utf-8-sig", "utf-16"):
            raw = (first + last).encode(encoding)
            data = memo[: a - 4] + struct.pack(">I", len(raw)) + raw
            index = FoxProMethodIndex(_pack_for_extractor(table, data), "forms.vcx")
            start = a + len(first.encode(encoding))
            stop = a + len(raw)
            assert index.by_name("forms.Panel.One").memo_byte_end_exclusive == start
            assert index.locate(start, stop).qualified_name == "forms.Panel.Two"
            assert index.locate(start - 1, stop) is None

    def test_ambiguous_names_shared_blocks_and_truncated_memos(self):
        from roam.languages.foxpro_lang import FoxProMethodIndex

        code = "PROCEDURE Click\nRETURN 7\nENDPROC"
        table, memo = _build_synthetic_scx_sct([{"objname": n, "methods": code} for n in ("Panel", "panel")])
        index = FoxProMethodIndex(_pack_for_extractor(table, memo), "forms.scx")
        assert index.by_name("forms.Panel.Click") is None
        start = memo.index(code.encode("ascii"))
        assert index.locate(start, start + 1).record_index == 0
        assert (
            FoxProMethodIndex(_pack_for_extractor(table, memo[: start + 3]), "forms.scx").locate(start, start + 1)
            is None
        )
        header, width = struct.unpack_from("<HH", table, 8)
        shared = bytearray(table)
        shared[header + width + 47 : header + width + 51] = table[header + 47 : header + 51]
        index = FoxProMethodIndex(_pack_for_extractor(bytes(shared), memo), "forms.scx")
        assert index.locate(start, start + 1) is None


class TestFoxProFieldReferences:
    def test_program_keeps_explicit_aliases_and_named_writes(self, tmp_path):
        from roam.languages.foxpro_lang import iter_foxpro_field_refs

        source = tmp_path / "batch.prg"
        source.write_text(
            "x = Ledger.Amount + ledger->amount\n"
            "UPDATE ledger SET active = IIF(x, y, z), ;\n"
            "  amount = 0, note = 'x,y' WHERE id = 4\n"
            "PROCEDURE Refresh\n"
            "REPLACE amount WITH '' IN ledger\n"
            "REPLACE ALL ledger->amount WITH x\n"
            "UPDATE other SET amount = ledger.amount\n"
            "REPLACE amount WITH ledger.amount IN other\n"
            "RETURN ledger -> Amount\n"
            "ENDPROC\n"
        )
        hits = list(iter_foxpro_field_refs(source, "LEDGER", "amount"))
        assert [(hit["qualified_name"], hit["line"], hit["kind"]) for hit in hits] == [
            ("batch", 1, "reference"),
            ("batch", 2, "write"),
            ("Refresh", 5, "write"),
            ("Refresh", 6, "write"),
            ("Refresh", 7, "reference"),
            ("Refresh", 8, "reference"),
            ("Refresh", 9, "reference"),
        ]
        assert all(hit["line_kind"] == "physical" for hit in hits)

    def test_field_evidence_rejects_text_unbound_names_and_conditions(self, tmp_path):
        from roam.languages.foxpro_lang import iter_foxpro_field_refs

        source = tmp_path / "menu.mpr"
        source.write_text(
            "SELECT ledger\nREPLACE amount WITH 0\n"
            "REPLACE amount WITH 0 IN another\n"
            "REPLACE other.amount WITH 0 IN ledger\n"
            "UPDATE ledger SET flag = 1 WHERE amount = 0\n"
            "UPDATE ledger SET flag = IIF(test, amount = 4, .F.)\n"
            "UPDATE ledger SET note = 'x,amount=3'\n"
            "msg = 'ledger.amount' + [ledger->amount] && ledger.amount\n"
            "* UPDATE ledger SET amount = 4\n"
            "TEXT TO stmt\nREPLACE amount WITH 0 IN ledger\nENDTEXT\n"
            "x = ccledger.amount + ledger.amount_old + obj.ledger.amount\n"
            "x = ledger.amount() + &ledger.amount\n"
            "PROCEDURE ledger.amount\nENDPROC\n"
        )
        assert list(iter_foxpro_field_refs(source, "ledger", "amount")) == []

    def test_field_evidence_binds_active_methods_and_original_byte_ranges(self, tmp_path):
        import pytest

        from roam.languages.foxpro_lang import FoxProMethodIndex, iter_foxpro_field_refs

        first = "PROCEDURE Init\r\n* ledger.amount\r\nENDPROC\r\n"
        second = "PROCEDURE Click\r\nREPLACE amount WITH ;\r\n  '' IN ledger\r\nx = ledger.amount\r\nENDPROC\r\n"
        table, memo = _build_synthetic_scx_sct(
            [
                {"objname": "Gone", "methods": second, "deleted": True},
                {"objname": "Panel", "methods": first + second},
                {"objname": "Note", "methods": second, "platform": "COMMENT"},
            ]
        )
        for form, companion in [("demo.scx", "demo.SCT"), ("demo.vcx", "demo.VCT")]:
            source = tmp_path / form
            source.write_bytes(table)
            with pytest.raises(ValueError):
                list(iter_foxpro_field_refs(source, "ledger", "amount"))
            (tmp_path / companion).write_bytes(memo)
            hits = list(iter_foxpro_field_refs(source, "ledger", "amount"))
            assert [(hit["line"], hit["method_line"], hit["kind"]) for hit in hits] == [
                (1001, 2, "write"),
                (1001, 4, "reference"),
            ]
            method = FoxProMethodIndex(_pack_for_extractor(table, memo), form).by_name("demo.Panel.Click")
            for hit in hits:
                assert hit["line_kind"] == "synthetic" and hit["qualified_name"] == method.qualified_name
                assert (hit["record_index"], hit["procedure_index"]) == (1, 1)
                assert hit["logical_source_sha256"] == method.logical_source_sha256
                assert memo[hit["memo_byte_start"] : hit["memo_byte_end_exclusive"]] == second.encode()
            (tmp_path / companion).write_bytes(memo[: method.memo_byte_start + 2])
            with pytest.raises(ValueError):
                list(iter_foxpro_field_refs(source, "ledger", "amount"))


class TestSCXIntegration:
    def test_full_pipeline_prg_to_scx(self, tmp_path):
        """Integration: .prg -> DO FORM -> .scx -> DO backup -> .prg"""
        # W478-followup: migrated from tempfile.mkdtemp + ignore_errors=True to
        # tmp_path so Windows handle-lock errors surface instead of silently
        # masking SQLite-handle leaks (Pattern-2 silent-swallow family).
        import subprocess

        tmpdir = str(tmp_path)
        subprocess.run(["git", "init"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmpdir, capture_output=True)

        # main.prg calls DO FORM myform
        (tmp_path / "main.prg").write_text("FUNCTION Main\n  DO FORM myform\nENDFUNC\n", encoding="utf-8")

        # backup.prg has a function
        (tmp_path / "backup.prg").write_text("FUNCTION backup\n  RETURN .T.\nENDFUNC\n", encoding="utf-8")

        # myform.scx/sct — form with a button that calls DO backup
        methods = "PROCEDURE Click\n  DO backup\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {"platform": "WINDOWS", "objname": "MyForm", "baseclass": "form"},
                {
                    "platform": "WINDOWS",
                    "objname": "cmdSave",
                    "parent": "MyForm",
                    "baseclass": "commandbutton",
                    "methods": methods,
                },
            ]
        )
        (tmp_path / "myform.scx").write_bytes(scx)
        (tmp_path / "myform.sct").write_bytes(sct)

        subprocess.run(["git", "add", "."], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=tmpdir, capture_output=True)

        # Run indexer
        from roam.index.indexer import Indexer

        indexer = Indexer(project_root=tmp_path)
        indexer.run(force=True)

        # Verify
        from roam.db.connection import open_db

        with open_db(project_root=tmp_path, readonly=True) as conn:
            # Should have 3 foxpro files: main.prg, backup.prg, myform.scx
            files = conn.execute("SELECT * FROM files WHERE language = 'foxpro'").fetchall()
            file_paths = {f["path"] for f in files}
            assert "main.prg" in file_paths
            assert "backup.prg" in file_paths
            assert "myform.scx" in file_paths

            # Symbols should include: Main (from main.prg), backup (from backup.prg),
            # myform (form class), Click (method in SCX)
            syms = conn.execute("SELECT * FROM symbols").fetchall()
            sym_names = {s["name"] for s in syms}
            assert "Main" in sym_names
            assert "backup" in sym_names
            assert "myform" in sym_names
            assert "Click" in sym_names

            # Should have cross-file edges
            edges = conn.execute("SELECT * FROM edges WHERE kind = 'call'").fetchall()
            assert len(edges) >= 1, "Should have at least one cross-file call edge"

    def test_scx_pipeline_parse_file(self, tmp_path):
        """parse_file should pack SCX+SCT into length-prefixed format."""
        # W478-followup: migrated to tmp_path; no DB handles here, but the
        # ignore_errors=True swallow pattern was unjustified — flip it.
        from roam.index.parser import parse_file

        methods = "PROCEDURE Init\n  RETURN\nENDPROC\n"
        scx, sct = _build_synthetic_scx_sct(
            [
                {
                    "platform": "WINDOWS",
                    "objname": "MyForm",
                    "baseclass": "form",
                    "methods": methods,
                },
            ]
        )
        (tmp_path / "test.scx").write_bytes(scx)
        (tmp_path / "test.sct").write_bytes(sct)

        tree, source, lang = parse_file(tmp_path / "test.scx")
        assert tree is None
        assert lang == "foxpro"
        assert source is not None
        # Source should be packed: 4-byte length header
        assert len(source) > 4
        scx_len = struct.unpack(">I", source[:4])[0]
        assert scx_len == len(scx)

        # Extractor should work on the packed data
        ext = FoxProExtractor()
        syms = ext.extract_symbols(None, source, "test.scx")
        classes = [s for s in syms if s["kind"] == "class"]
        assert len(classes) == 1
        meths = [s for s in syms if s["kind"] == "method"]
        assert len(meths) == 1
        assert meths[0]["name"] == "Init"


class TestFoxProCompanions:
    def test_class_library_exposes_distinct_top_level_classes(self):
        controls = [
            {"objname": "Ignored", "platform": "COMMENT"},
            {"objname": "Hidden", "deleted": True},
            {"objname": "Dialog", "baseclass": "Form", "methods": "PROCEDURE Init\nENDPROC"},
            {"objname": "Button", "baseclass": "CommandButton", "parent": "Dialog"},
            {"objname": "DIALOG", "baseclass": "Form"},
            {"objname": "Theme", "class_name": "Palette"},
            {"objname": ""},
        ]
        table, memo = _build_synthetic_scx_sct(controls)
        ext = FoxProExtractor()
        packed = _pack_for_extractor(table, memo)
        syms = ext.extract_symbols(None, packed, "widgets.VCX")
        classes = [s for s in syms if s["kind"] == "class"]
        assert [s["name"] for s in classes] == ["widgets", "Dialog", "Theme"]
        assert classes[1]["qualified_name"] == "widgets.Dialog"
        assert classes[2]["signature"] == "DEFINE CLASS Theme AS Palette"
        method = next(s for s in syms if s["kind"] == "method")
        assert method["parent_name"] == classes[1]["qualified_name"]
        assert [s["name"] for s in ext.extract_symbols(None, packed, "widgets.scx") if s["kind"] == "class"] == [
            "widgets"
        ]

    def test_class_library_declared_name_can_match_the_file(self):
        table, memo = _build_synthetic_scx_sct([{"objname": "Dialog", "baseclass": "Form"}])
        ext = FoxProExtractor()
        symbols = ext.extract_symbols(None, _pack_for_extractor(table, memo), "dialog.vcx")
        assert [(s["name"], s["signature"]) for s in symbols] == [("Dialog", "DEFINE CLASS Dialog AS Form")]
        assert ext.extract_symbols(None, _pack_for_extractor(table, b""), "dialog.vcx") == []

    @staticmethod
    def _pair(name):
        return _build_synthetic_scx_sct(
            [
                {
                    "platform": "WINDOWS",
                    "objname": "Widget",
                    "baseclass": "custom",
                    "methods": f"PROCEDURE {name}\n  DO RefreshView\nENDPROC\n",
                }
            ]
        )

    def test_class_library_with_dotted_name_and_distinct_memo(self, tmp_path):
        from roam.index.parser import parse_file

        table, memo = self._pair("Repaint")
        _, decoy = self._pair("WrongFn")
        path = tmp_path / "view.base.VCX"
        path.write_bytes(table)
        (tmp_path / "view.base.VcT").write_bytes(memo)
        (tmp_path / "view.base.sct").write_bytes(decoy)
        (tmp_path / "view.vct").write_bytes(decoy)
        tree, source, lang = parse_file(path)
        assert lang == "foxpro"
        extractor = FoxProExtractor()
        syms = extractor.extract_symbols(tree, source, path.name)
        assert [s["name"] for s in syms if s["kind"] == "method"] == ["Repaint"]
        refs = extractor.extract_references(tree, source, path.name)
        assert any(r["target_name"] == "RefreshView" and r["source_name"].endswith(".Repaint") for r in refs)

    def test_form_only_memo_change_reindexes_even_with_same_times(self, tmp_path):
        import os
        import subprocess

        from roam.db.connection import open_db
        from roam.index.incremental import file_hash, get_index_changed_files
        from roam.index.indexer import Indexer, _count_lines

        table, old = self._pair("DrawA")
        new_table, new = self._pair("DrawB")
        assert table == new_table and len(old) == len(new)
        path, memo = tmp_path / "view.scx", tmp_path / "view.sct"
        path.write_bytes(table)
        memo.write_bytes(old)
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        Indexer(project_root=tmp_path).run(force=True)
        with open_db(project_root=tmp_path, readonly=True) as conn:
            assert conn.execute("SELECT count(*) FROM symbols WHERE name='DrawA'").fetchone()[0] == 1
            assert get_index_changed_files(conn, [path.name], tmp_path) == ([], [], [])
            # The memo participates in invalidation, not physical file metrics.
            assert conn.execute("SELECT line_count FROM files WHERE path=?", (path.name,)).fetchone()[
                0
            ] == _count_lines(table)
            digest = file_hash(path)
            stamp = memo.stat()
            memo.write_bytes(new)
            os.utime(memo, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            assert get_index_changed_files(conn, [path.name], tmp_path) == ([], [path.name], [])
            assert file_hash(path) != digest
        Indexer(project_root=tmp_path).run()
        with open_db(project_root=tmp_path, readonly=True) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM symbols")}
            assert "DrawB" in names and "DrawA" not in names
            memo.unlink()
            assert get_index_changed_files(conn, [path.name], tmp_path) == ([], [path.name], [])

    def test_absent_form_memo_is_incomplete(self, tmp_path):
        from roam.index.parser import active_parse_issues, parse_file

        table, _ = self._pair("Save")
        path = tmp_path / "view.scx"
        path.write_bytes(table)
        issues = {}
        token = active_parse_issues.set(issues)
        try:
            _, _, language = parse_file(path)
        finally:
            active_parse_issues.reset(token)
        assert language == "foxpro"
        assert issues.get(path) == "unreadable"


def test_memo_pairing_does_not_choose_first_case_variant(tmp_path, monkeypatch):
    from roam.index.parser import _find_sct_path

    table = tmp_path / "list.view.vcx"
    memo = tmp_path / "list.view.vct"
    other = tmp_path / "LIST.VIEW.VCT"
    memo.write_bytes(b"one")
    # Simulate both names even on a case-insensitive Windows host.
    monkeypatch.setattr(type(tmp_path), "iterdir", lambda self: iter((memo, other)))
    assert _find_sct_path(table) is None


def test_memo_lookup_scope_is_bounded_and_never_caches_method_bytes(tmp_path, monkeypatch):
    from roam.index.incremental import file_hash
    from roam.index.parser import memo_lookup_scope

    table = tmp_path / "dialog.scx"
    table.write_bytes(b"form")
    memo = tmp_path / "dialog.sct"
    memo.write_bytes(b"one")
    scans = []
    original = type(tmp_path).iterdir

    def counted(folder):
        scans.append(folder)
        return original(folder)

    monkeypatch.setattr(type(tmp_path), "iterdir", counted)
    with memo_lookup_scope():
        old = file_hash(table)
        memo.write_bytes(b"two")
        current = file_hash(table)
        assert current != old
        assert file_hash(table) == current
    assert scans == [tmp_path]
    memo.unlink()
    with memo_lookup_scope():
        assert file_hash(table) != current
    assert scans == [tmp_path, tmp_path]


class TestProcedureFrame:
    """A portable scaffold needs explicit evidence and unresolved work areas."""

    @staticmethod
    def _invoke(target, *options, status=0, alias="algo", text=False):
        import json

        from click.testing import CliRunner

        from roam.cli import cli

        args = [] if text else ["--json"]
        result = CliRunner().invoke(cli, [*args, alias, "--procedure-frame", target, *options])
        assert result.exit_code == status, (result.output, result.exception)
        if text:
            return result.output
        data = json.loads(result.stdout)
        assert data["mode"] == "procedure_frame"
        if status:
            assert data["summary"]["partial_success"] is True
            assert data["summary"]["status"] == "invalid_procedure_frame"
            assert data["observations"] == []
        return data

    @staticmethod
    def _index(root, monkeypatch):
        import subprocess

        from roam.index.indexer import Indexer

        monkeypatch.chdir(root)
        subprocess.run(["git", "init", "-q"], check=True)
        subprocess.run(["git", "add", "."], check=True)
        # A committed fixture keeps index freshness independent of frame completeness.
        subprocess.run(
            ["git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid", "commit", "-qm", "Fixture"],
            check=True,
        )
        Indexer(project_root=root).run(force=True, quiet=True)

    def test_isolates_routine_masks_literals_and_discloses_unknowns(self, tmp_path, monkeypatch):
        source = tmp_path / "batch.prg"
        source.write_text(
            """\
DO Startup
PROCEDURE Post
LPARAMETERS amount, ;
    reason AS String
PUBLIC roundingMode
PRIVATE scratch
SELECT invoices
REPLACE balance WITH ROUND(m.amount,2), paid WITH .T. IN ledger
REPLACE status WITH 'open'
REPLACE audit->value WITH amount
SELECT id FROM invoices JOIN items ON invoices.id = items.id INTO CURSOR staged
SCAN
SET ORDER TO invoiceNo
=STRTOFILE(m.reason, 'private.txt')
=SQLEXEC(handle, 'SELECT id FROM fake')
DO FORM Dialog
DO Refresh IN tools
ENDSCAN
SELECT (aliasName)
REPLACE &field WITH amount
* REPLACE fake WITH 1 IN fake
NOTE =MESSAGEBOX("fake")
TEXT TO ignored
DELETE FROM fake
ENDTEXT
msg = "SELECT fake && MESSAGEBOX('fake')" && ROUND(m.fake, 2)
obj.ROUND(amount, 2)
ENDPROC
PROCEDURE Other
DELETE FROM fake
ENDPROC
""",
            encoding="utf-8",
        )
        self._index(tmp_path, monkeypatch)
        data = self._invoke("batch.prg:post", "--limit", "0")
        found = {(o["kind"], o["name"]): o["line"] for o in data["observations"]}
        assert (
            found.items()
            >= {
                ("input", "amount"): 3,
                ("input", "reason"): 3,
                ("public", "roundingMode"): 5,
                ("private", "scratch"): 6,
                ("work_area", "invoices"): 7,
                ("field_write", "ledger.balance"): 8,
                ("field_write", "ledger.paid"): 8,
                ("memory", "amount"): 8,
                ("rounding", "ROUND"): 8,
                ("implicit_write", "status"): 9,
                ("field_write", "audit.value"): 10,
                ("table_read", "invoices"): 11,
                ("table_read", "items"): 11,
                ("cursor", "staged"): 11,
                ("order", "SCAN"): 12,
                ("order", "SET ORDER"): 13,
                ("file_write", "STRTOFILE"): 14,
                ("connection", "SQLEXEC"): 15,
                ("window", "DO FORM"): 16,
                ("call", "Refresh"): 17,
                ("dynamic", "SELECT"): 19,
                ("dynamic", "REPLACE"): 20,
            }.items()
        )
        assert ("field_write", "invoices.status") not in found
        assert data["summary"]["partial_success"] is True
        assert data["summary"]["unresolved_statements"] == 3
        assert data["line_kind"] == "physical"
        assert data["qualified_name"] == "Post"
        assert "fake" not in str(data) and "private.txt" not in str(data)
        assert sum(o["count"] for o in data["observations"] if o["kind"] == "rounding") == 1
        prefix = self._invoke("batch.prg:batch", alias="math")
        assert [(o["kind"], o["name"]) for o in prefix["observations"]] == [("call", "Startup")]
        assert prefix["summary"]["partial_success"] is False
        limited = self._invoke("batch.prg:Post", "--limit", "1")
        assert limited["observations"] == data["observations"][:1]
        assert limited["summary"]["omitted"] == len(data["observations"]) - 1
        assert limited["summary"]["unresolved_statements"] == 3
        assert "VERDICT:" in self._invoke("batch.prg:Post", text=True)
        source.write_text("PROCEDURE Post\nENDPROC\n", encoding="utf-8")
        assert "index" in self._invoke("batch.prg:Post", status=2)["summary"]["verdict"]

    def test_memo_offsets_method_lines_and_memo_only_change(self, tmp_path, monkeypatch):
        import hashlib

        code = b"PROCEDURE Save\r\n\r\nREPLACE ok WITH .T. IN orders\r\nENDPROC\r\n"
        table, memo = _build_synthetic_scx_sct(
            [
                {"objname": "Dialog", "baseclass": "Form", "methods": "PROCEDURE Init\r\nENDPROC\r\n" + code.decode()},
                {
                    "objname": "Button",
                    "baseclass": "CommandButton",
                    "methods": "PROCEDURE Save\nDELETE FROM other\nENDPROC",
                },
            ]
        )
        (tmp_path / "edit.scx").write_bytes(table)
        sidecar = tmp_path / "edit.SCT"
        sidecar.write_bytes(memo)
        self._index(tmp_path, monkeypatch)
        target = "edit.scx:edit.Dialog.Save"
        data = self._invoke(target)
        assert data["line_kind"] == "method_relative"
        method = data["foxpro_method"]
        assert memo[method["memo_byte_start"] : method["memo_byte_end_exclusive"]] == code
        assert data["memo_sha256"] == hashlib.sha256(memo).hexdigest()
        assert data["table_sha256"] == hashlib.sha256(table).hexdigest()
        assert data["observations"] == [{"kind": "field_write", "name": "orders.ok", "line": 3, "count": 1}]
        assert data["summary"]["partial_success"] is False
        self._invoke("edit.scx:Save", status=2)
        sidecar.write_bytes(memo.replace(b"orders", b"people"))
        self._invoke(target, status=2)
        sidecar.unlink()
        self._invoke(target, status=2)

    def test_rejects_ambiguous_mixed_or_missing_targets(self, tmp_path, monkeypatch):
        (tmp_path / "repeat.prg").write_text("PROC A\nENDPROC\nPROC a\nENDPROC\n", encoding="utf-8")
        self._index(tmp_path, monkeypatch)
        for args in [
            ("repeat.prg:a",),
            ("repeat.prg:missing",),
            ("repeat.prg",),
            ("repeat.prg:a", "--list-tasks"),
            ("repeat.prg:a", "--limit", "-1"),
        ]:
            self._invoke(*args, status=2)

    def test_distinguishes_dispatch_from_effects_and_reports_statement_counts(self, tmp_path, monkeypatch):
        (tmp_path / "transport.prg").write_text(
            """\
FUNCTION Send(payload)
LOCAL ARRAY lookup(2)
client = CREATEOBJECT("PrivateClass")
client.url = "https://example.invalid"
IF client.ready
client.Run(payload)
client.run(payload)
Decode(client.body)
ENDIF
n = lookup(1)
QUERY = 'client.Decoy()'
x = obj.SQLEXEC(handle)
SELECT customer
x = sales->amount
USE inventory ALIAS stock
APPEND BLANK IN stock
DELETE ALL
GOTO TOP
RETURN CleanUp()
ENDFUNC
""",
            encoding="utf-8",
        )
        self._index(tmp_path, monkeypatch)
        data = self._invoke("transport.prg:Send")
        found = {(o["kind"], o["name"]): (o["line"], o["count"]) for o in data["observations"]}
        assert (
            found.items()
            >= {
                ("input", "payload"): (1, 1),
                ("construction", "CREATEOBJECT"): (3, 1),
                ("member_write", "client.url"): (4, 1),
                ("member", "client.ready"): (5, 1),
                ("method_call", "client.Run"): (6, 2),
                ("call", "Decode"): (8, 1),
                ("method_call", "obj.SQLEXEC"): (12, 1),
                ("field_reference", "sales.amount"): (14, 1),
                ("table_open", "inventory"): (15, 1),
                ("table_write", "stock"): (16, 1),
                ("implicit_write", "DELETE"): (17, 1),
                ("order", "GOTO TOP"): (18, 1),
                ("call", "CleanUp"): (19, 1),
            }.items()
        )
        assert all(kind != "connection" for kind, _ in found)
        assert not any(token in str(data) for token in ("PrivateClass", "example.invalid", "lookup", "Decoy"))

    def test_empty_frame_never_implies_no_dependencies(self, tmp_path, monkeypatch):
        (tmp_path / "quiet.prg").write_text("RETURN .T.\n", encoding="utf-8")
        self._index(tmp_path, monkeypatch)
        data = self._invoke("quiet.prg:quiet")
        assert data["observations"] == []
        assert data["summary"]["total_groups"] == 0
        assert "static" in data["summary"]["verdict"].lower()
        assert "cannot establish isolation" in data["definition"]

    def test_scoped_menu_class_and_truncation_keep_unresolved_signals(self, tmp_path, monkeypatch):
        menu = [f"n = goods.column{i}" for i in range(513)]
        (tmp_path / "edit.mpr").write_text("\n".join([*menu, "REPLACE price WITH n"]), encoding="utf-8")
        table, memo = _build_synthetic_scx_sct(
            [{"objname": "Worker", "baseclass": "Custom", "methods": "PROC Finish\nUPDATE jobs SET done=.T.\nENDPROC"}]
        )
        (tmp_path / "tasks.vcx").write_bytes(table)
        (tmp_path / "tasks.vct").write_bytes(memo)
        self._index(tmp_path, monkeypatch)
        cls = self._invoke("tasks.vcx:tasks.Worker.Finish")
        assert cls["observations"] == [{"kind": "table_write", "name": "jobs", "line": 2, "count": 1}]
        data = self._invoke("edit.mpr:edit", "--limit", "0")
        assert data["summary"]["partial_success"] is True
        assert data["summary"]["total_groups"] == 514
        assert data["summary"]["omitted"] == 2
        assert len(data["observations"]) == 512
        assert data["observations"][0]["kind"] == "implicit_write"
        assert data["observations"][0]["line"] == 514
