# Docs

Conventions for the markdown files in this directory, `AGENTS.md`, `CLAUDE.md`
and `.agents/skills/**`:

- Reference code as `` `path/to/file.py::symbol` `` — never `file.py` plus a
  line number. Line numbers rot silently; a symbol reference either resolves
  or fails CI. `symbol` may be a module-level def/class/constant, a method
  (`path/to/file.py::Class::method`), a nested helper, or a pytest node id
  (`path/to/tests/test_x.py::TestClass::test_y`). An unqualified first
  segment must name exactly one def/class/binding in its file — qualify it
  otherwise. (The `path/to/` prefix here is a placeholder; real references
  use repo-relative paths.)
- `scripts/ci/check_doc_refs.py` enforces this on every PR: it fails on
  `path.ext:<line>` references and on `path.ext::symbol` references whose
  file or symbol does not resolve (Python via `ast`; other extensions by a
  word search for the last symbol segment — best-effort, a match in a
  comment or string counts — applied to any existing file; a missing file
  fails for `.py` and the supported extensions, and is ignored otherwise so
  `os.path::join`-style uses stay clean). No project code is imported.
  `docs/adr/` is exempt: ADRs are historical records.
