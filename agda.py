import re

from errors import TaskFailure
from gitops import list_paths

AGDA_NAME_RE = re.compile(r"[^\W\d_][\w'\-]*")
AGDA_BLOCK_KEYWORDS = ("record", "data", "postulate")
AGDA_PASS_THROUGH_KEYWORDS = ("open", "import", "private", "public")


def strip_agda_comments(text):
    out = []
    i, depth = 0, 0
    while i < len(text):
        if depth:
            if text.startswith("{-", i):
                depth += 1
                i += 2
            elif text.startswith("-}", i):
                depth -= 1
                i += 2
            else:
                out.append(text[i] if text[i] == "\n" else " ")
                i += 1
        elif text.startswith("{-", i):
            depth = 1
            i += 2
        elif text.startswith("--", i):
            while i < len(text) and text[i] != "\n":
                i += 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def agda_definition_names(text):
    text = strip_agda_comments(text)
    name = AGDA_NAME_RE.pattern
    names = set(re.findall(rf"(?m)^\s*({name})\s*[:=]", text))
    names.update(
        re.findall(
            rf"(?m)^\s*(?:record|data|postulate|field|constructor|instance)\s+({name})",
            text,
        )
    )
    names.update(re.findall(rf"(?m)^\s*({name})\s+[^\s:=]+\s*=", text))
    return names


def agda_items(text):
    items = []
    current = None
    for line in strip_agda_comments(text).splitlines():
        if not line.strip():
            continue
        if line[0] in " \t":
            if current is not None:
                current[2].append(line)
            continue
        parts = line.split()
        token = parts[0]
        if token in AGDA_BLOCK_KEYWORDS:
            name = parts[1] if len(parts) > 1 and AGDA_NAME_RE.fullmatch(parts[1]) else None
            definition = True
        elif token == "module":
            name = parts[1] if len(parts) > 1 and AGDA_NAME_RE.fullmatch(parts[1]) else None
            definition = False
        elif token in AGDA_PASS_THROUGH_KEYWORDS or not AGDA_NAME_RE.fullmatch(token):
            name, definition = None, False
        else:
            name, definition = token, True
        if current is not None and definition and current[1] and current[0] == name:
            current[2].append(line)
            continue
        current = (name, definition, [line])
        items.append(current)
    return items


def changed_agda_files(worktree):
    paths = set(list_paths(worktree, "*.agda", label="agda"))
    return sorted(path for path in paths if path and not path.startswith("spec/"))


def postulate_violations(worktree, files):
    """Report postulate declarations in the given non-spec Agda files."""
    violations = []
    for rel in files:
        if rel.startswith("spec/"):
            continue
        path = worktree / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
        for lineno, line in enumerate(strip_agda_comments(text).splitlines(), 1):
            if re.match(r"^\s*(?:(?:private|public)\s+)?postulate(?:\s|$)", line):
                violations.append(f"{rel}:{lineno}: postulate is not allowed")
    return violations


def proof_spec_violations(worktree, changed):
    """Collect Agda definitions in *changed* files that prove nothing against the spec.

    A definition passes if it mentions a name defined under spec/, or is
    (transitively) referenced by a definition that does; spec-free helpers
    used by spec proofs are allowed. The parser is approximate: it works on
    comment-stripped top-level items, so mixfix operators, private blocks,
    and definitions nested in module blocks are not checked.
    """
    if not changed:
        return []
    changed = set(changed)
    spec_names = set()
    for path in sorted(worktree.glob("spec/**/*.agda")):
        try:
            spec_names |= agda_definition_names(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
    definitions = []
    for path in sorted(worktree.rglob("*.agda")):
        rel = path.relative_to(worktree).as_posix()
        if rel.startswith("spec/"):
            continue
        try:
            items = agda_items(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
        definitions.extend((rel, item) for item in items if item[1] and item[0])
    covered = set()
    for index, (_, item) in enumerate(definitions):
        text = "\n".join(item[2])
        if any(
            re.search(rf"(?<![\w'\-]){re.escape(name)}(?![\w'\-])", text)
            for name in spec_names
        ):
            covered.add(index)
    while True:
        progressed = False
        for index in sorted(covered):
            text = "\n".join(definitions[index][1][2])
            for other, (_, oitem) in enumerate(definitions):
                if other in covered or not oitem[0]:
                    continue
                if re.search(rf"(?<![\w'\-]){re.escape(oitem[0])}(?![\w'\-])", text):
                    covered.add(other)
                    progressed = True
        if not progressed:
            break
    return sorted(
        f"{rel}: '{item[0]}' does not prove anything against the spec"
        for index, (rel, item) in enumerate(definitions)
        if rel in changed and index not in covered
    )