"""Extract search queries from MCP tool call arguments."""

from __future__ import annotations

import logging
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

from memtomem_stm.proxy.privacy import contains_sensitive_content
from memtomem_stm.surfacing.config import SurfacingConfig

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_HEX_RE = re.compile(r"^[0-9a-f]{24,}$", re.I)
_SEMANTIC_KEYS = {"query", "search", "path", "file", "url", "topic", "name", "title", "description"}
_PATH_KEYS = {"path", "file", "filepath", "file_path", "filename"}
# A Windows drive prefix, only when a separator follows (``C:\``, ``C:/``).
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:(?=[\\/])")
# Grep/Glob carry their search target in ``pattern`` (or ``glob``); tokenizing
# it turns one opaque regex/glob token into searchable words so the query can
# clear ``min_query_tokens`` and surfacing actually fires for those tools.
_PATTERN_KEYS = {"pattern", "glob"}
# Sentence ends for ``_first_sentence``, in the order its earlier cut tries them.
_SENTENCE_ENDS = (". ", "! ", "? ")
# How many times the characters a call's boundary texts are built from
# ``_dropped_label_refusal`` may scan before the call yields no query.
_BOUNDARY_SCAN_FACTOR = 2

# --- Native-tool (``server == "builtin"``) extraction --------------------------
# Hook calls carry raw shell commands and absolute paths. Sent verbatim, shell
# syntax and home-directory prefixes matched whatever memory happened to mention
# them. The rules below are deliberately regex-level: the text is never
# executed, so a quoting-exact shell parse buys nothing, and ``shlex`` both
# mis-splits operators glued to words (``a.py|head``) and raises on heredoc
# bodies containing an apostrophe.
_BUILTIN_SERVER = "builtin"
_COMMAND_KEYS = {"command", "cmd"}
# Only the head of a command is read. The rules below are regex-level and some
# rescan runs of digits or dashes, so their cost grows with the square of the
# input; capping it bounds a hook call's extraction at a few milliseconds. The
# privacy scan still reads the whole value. (The pre-builtin path read 400.)
_MAX_COMMAND_CHARS = 1000
_PATH_STOP_TOKENS = frozenset({"src", "lib", "tests", "test", "packages", "pkg"})
_HEX8_RE = re.compile(r"^[0-9a-f]{8}$", re.I)
_HOME_PREFIX_RE = re.compile(r"^(?:~/|/Users/[^/]+/|/home/[^/]+/)")
# Two scratchpad rules. Shell commands use the broad one: commands naming temp
# paths mix repositories with many throwaway probe directories
# (``/tmp/rv1/x.py``), and the replay measured ``/tmp`` commands as low-yield.
# Every Read under a non-Claude ``/tmp/<dir>/`` in a month of transcripts was,
# by directory name, a repository worktree or clone, so path arguments (Read,
# Grep, Glob) use the narrow rule: only Claude Code's own temp root, which it
# names ``claude-<uid>`` under the OS temp dir, plus the per-user ``$TMPDIR``
# (``/var/folders/…`` on macOS).
# ``/var`` is a symlink to ``/private/var`` on macOS and tools print either
# spelling, so both rules list both.
_SCRATCH_PREFIXES = (
    "/private/tmp/",
    "/tmp/",
    "/var/folders/",
    "/private/var/folders/",
    "$TMPDIR",
    "${TMPDIR}",
)
_ARG_SCRATCH_PREFIXES = ("$TMPDIR", "${TMPDIR}")
_CLAUDE_TEMP_ROOT_RE = re.compile(r"^/(?:private/)?tmp/claude-[0-9]+(?:/|$)")
# A path argument is the whole value, in canonical form (no trailing slash), so
# the directory itself is matched too. A shell path token is cut by a regex and
# may stop short of the real path (``/private/var/folders+x/…``), so shell
# commands match descendants only, through ``_SCRATCH_PREFIXES``.
_ARG_VAR_FOLDERS_RE = re.compile(r"^(?:/private)?/var/folders(?:/|$)")
# A shell word that is a temp directory itself (``ls /private/tmp``) names no
# topic, so it yields no tokens. Only the word is dropped, not its segment: the
# rest of the segment (``find ~ /private/tmp -name x``) may still be the work.
# Matched on the whole raw word, unlike the cut path token, and only bare or in
# one pair of matching quotes: ``/tmp+x/…``, ``'/private/var/folders,'`` and the
# fragment ``'/private/tmp`` of a quoted path with a space are not the temp
# directory.
_SHELL_TEMP_DIR_WORD_RE = re.compile(r"""^(['"]?)(?:/private)?/(?:tmp|var/folders)/*\1$""")
_TEMP_ROOT_RE = re.compile(r"^/(?:private/)?tmp/")
_SEGMENT_SPLIT_RE = re.compile(r"\n|;|&&|\|\||\|")
_LEADING_ASSIGNMENTS_RE = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")
_INLINE_PYTHON_RE = re.compile(r"^\s*(?:uv\s+run\s+)?python[0-9.]*\s+(?:-c\b|-(?:\s|$))")
# The quoted program after ``-c`` is emptied before segment splitting, so a
# ``;`` or newline inside it cannot split it into pseudo-commands.
_INLINE_CODE_RE = re.compile(r"""(python[0-9.]*\s+-c\s+)('[^']*'|"(?:[^"\\]|\\.)*")""")
# ``2>&1`` / ``>&-`` duplicate a descriptor and name no file; the next word
# is an argument. Other redirections are removed together with their target.
_FD_DUP_RE = re.compile(r"\d*[<>]&(?:\d+|-)(?!\S)")
_REDIRECT_RE = re.compile(r"&?\d*[<>]+&?\s*\S+")
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w$])(?:(?:~|\$\{?\w+\}?)(?:/[\w.@-]+)+|/?[\w.@-]+(?:/[\w.@-]+)+)"
)
_BARE_FILE_RE = re.compile(r"^[\w@-]+(?:\.[\w-]+)+$")
_WORD_RE = re.compile(r"^[A-Za-z][\w-]*$")
_SHELL_NOISE_WORDS = frozenset(
    {
        # inspection / plumbing verbs
        "sed", "cat", "head", "tail", "wc", "ls", "echo", "grep", "rg", "find", "awk",
        "xargs", "sleep", "true", "false", "git", "gh", "uv", "run", "cd", "printf",
        "sort", "uniq", "cut", "tr", "jq", "python", "python3", "bash", "sh", "env",
        "export", "source", "mkdir", "rm", "cp", "mv", "touch", "diff", "which",
        "time", "timeout", "nohup", "sudo", "exit",
        # shell keywords
        "for", "in", "do", "done", "if", "then", "else", "elif", "fi", "while", "set",
    }
)  # fmt: skip


def _string_leaves(value: Any) -> list[str]:
    """Every string inside ``value``, in order: dict keys and values, list
    and tuple items, and the value itself when it is a string. Iterative, so
    deeply nested tool arguments cannot raise ``RecursionError``."""
    leaves: list[str] = []
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            leaves.append(item)
        elif isinstance(item, dict):
            stack.extend(reversed([x for kv in item.items() for x in kv]))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))
    return leaves


class ContextExtractor:
    """Extract a search query from tool call context."""

    def extract_query(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        config: SurfacingConfig,
        *,
        context_query: str | None = None,
        cwd: str | None = None,
    ) -> str | None:
        """``cwd`` is the hook call's working directory; it only affects
        native-tool (``server == "builtin"``) extraction, where paths under it
        are made relative before tokenizing."""
        tool_cfg = config.context_tools.get(tool)
        template = tool_cfg.query_template if tool_cfg else ""

        # An agent-provided query is used verbatim, so the engine's own check
        # sees it whole. A per-tool template still wins over it.
        if not template:
            # 2. Explicit context_query parameter (preferred path from the
            # proxy, which extracts ``_context_query`` from upstream args and
            # forwards it via this kwarg without re-inserting it).
            if isinstance(context_query, str) and context_query.strip():
                return self._validate_query(context_query, config, server, tool)
            # 3. Legacy: kept for direct engine callers and tests that still
            # pass ``_context_query`` inside ``arguments``.
            cq = arguments.get("_context_query")
            if isinstance(cq, str) and cq.strip():
                return self._validate_query(cq, config, server, tool)

        # Every other route reshapes its inputs before the engine's check sees
        # the query: path and pattern tokenizing splits ``ghp_…`` into
        # ``ghp …``, tool-name padding splits the name, ``{arg.email}_log``
        # breaks an address's word boundary, ``str()`` of a list escapes a
        # tab. So sensitive content is checked once, here, on every raw input
        # those routes read: the server and tool names, the template and every
        # argument string, nested ones included. On a match, a route that
        # yields a query returns the raw inputs in its place, so the engine
        # sees them whole, even when the sensitive value is one the route
        # would not have used. A route that yields no query still yields none:
        # a secret does not turn a call without retrieval intent into one.
        raw = [
            server,
            tool,
            template,
            *(leaf for _, value in sorted(arguments.items()) for leaf in _string_leaves(value)),
        ]
        sensitive_raw: str | None = None
        if any(contains_sensitive_content(v) for v in raw):
            sensitive_raw = " ".join(v.strip() for v in raw if v.strip())

        # 1. Per-tool template
        if template:
            rendered = self._apply_template(template, server, tool, arguments)
            if rendered is None:
                return None
            # Whether the template yields a query is decided by its token
            # floor alone. ``_validate_query`` lets a sensitive query through
            # regardless, which would turn a short render into a query only
            # because it holds a secret, whether an input carried it or the
            # interpolation assembled it (``{arg.label}={arg.value}``).
            if len(rendered.split()) < config.min_query_tokens:
                return None
            return sensitive_raw or rendered

        if server == _BUILTIN_SERVER:
            # With a sensitive raw input the raw inputs are the query whenever
            # the route yields one, so its dropped-label check is skipped: over
            # its budget it would yield none, turning that refusal into a
            # ``no_query`` skip.
            result = self._extract_builtin(
                arguments, config, cwd, check_dropped_label=sensitive_raw is None
            )
            return sensitive_raw if sensitive_raw and result is not None else result

        # 3. Heuristic extraction — prioritize argument values over tool name.
        # Two rules here reshape what the query holds: a path argument is
        # split on ``\`` and loses a drive prefix (#1748), and free text is cut
        # at its earliest sentence end (#1749). The assembled query is what the
        # engine's check scans, and either rule can hide what an earlier form
        # shows: a separator glued to a path (``password =\aa\bb``), the
        # tool-name padding a one-token path needs (``C:\aa\bb\cc pwd =probe``),
        # or a credential label the shorter cut drops while its value is
        # another argument (``… password`` and ``=…``). So the query is also
        # built with each rule at its earlier form, alone and together, and the
        # first of those that is flagged is returned as it is, the one with
        # both earlier rules first: a query flagged with either rule or both at
        # their earlier form is still flagged, and one flagged before both is
        # the same string, with the same skip reason, digest and token count.
        # With a sensitive raw input, whether a query exists is decided by the
        # query both earlier rules give.
        # Either cut can also drop a label whose value is the next argument
        # (``… Then use the password`` and ``=…``) from every query above. A
        # query none of the checks above flags is therefore returned only
        # after ``_dropped_label_refusal`` has checked each cut value, whole,
        # against the sent text right after it.
        wholes: dict[int, str] = {}
        variants = self._heuristic_parts(arguments, config.min_query_tokens, wholes)
        earlier_parts = variants[(False, False)]
        legacy = self._assemble(earlier_parts, tool, config)
        if sensitive_raw is not None:
            return sensitive_raw if legacy is not None else None
        parts = variants[(True, True)]
        if parts == earlier_parts:
            return self._unless_dropped_label(legacy, parts, wholes, tool, config)
        if legacy is not None and contains_sensitive_content(legacy):
            return legacy
        # One rule at its earlier form: only when both rules changed the parts.
        for rules in ((True, False), (False, True)):
            mixed_parts = variants[rules]
            if mixed_parts in (earlier_parts, parts):
                continue
            mixed = self._assemble(mixed_parts, tool, config)
            if mixed is not None and contains_sensitive_content(mixed):
                return mixed
        query = self._assemble(parts, tool, config)
        return self._unless_dropped_label(query, parts, wholes, tool, config)

    def _unless_dropped_label(
        self,
        query: str | None,
        parts: list[str],
        wholes: dict[int, str],
        tool: str,
        config: SurfacingConfig,
    ) -> str | None:
        """``_dropped_label_refusal`` of ``query`` with the parts it is sent as
        (tool-name padding included). ``None`` stays ``None``: the check never
        turns a call without a query into one."""
        if query is None:
            return None
        return self._dropped_label_refusal(query, self._padded(parts, tool, config), wholes)

    @staticmethod
    def _dropped_label_refusal(query: str, sent: list[str], wholes: dict[int, str]) -> str | None:
        """``query``, the first flagged boundary text, or ``None`` when the
        check would scan more than its budget.

        ``sent`` is ``query``'s parts as they are sent, in order; ``wholes``
        maps the index of each part the first-sentence cut shortened to the
        whole value. A part's boundary text is its whole value, a space, and
        the next sent part with text in it: a label the cut dropped next to
        the value that is sent after it. Nothing before the whole value is in
        it, so this check never pairs a value the cut dropped with a label
        before it. The engine refuses a flagged text, recording only its
        digest and token count, so it is never sent. A flagged ``query`` is
        returned as it is.

        A whole value with no sent part after it is not scanned: alone it is
        the raw argument the caller's raw scan already passed, with each
        ``\\n`` made a space and its ends stripped, and no privacy rule reads
        those differently (``TestWholeValueSkipEquivalence`` pins this).

        A run of parts whose cut is empty shares the same next part, so the
        boundary texts together can be far longer than the call: N such parts
        before one long part repeat it N times. Extraction runs on the event
        loop, so before any scan the total length of the boundary texts is
        compared with ``_BOUNDARY_SCAN_FACTOR`` times the characters of every
        whole value and sent part (each counted once, as it is when no next
        part is shared). Over that, the call yields no query (the engine
        skips it as ``no_query``): nothing is sent, and no boundary text is
        scanned. ``no_query`` also counts calls whose arguments give no query,
        so this case is logged at DEBUG, with its lengths only.
        """
        if not wholes or contains_sensitive_content(query):
            return query
        following: dict[int, str] = {}
        after = ""
        for i in range(len(sent) - 1, -1, -1):
            if i in wholes and after:
                following[i] = after
            if sent[i].strip():
                after = sent[i]
        cost = sum(len(wholes[i]) + 1 + len(f) for i, f in following.items())
        read = sum(map(len, wholes.values())) + sum(map(len, sent)) + len(wholes)
        if cost > _BOUNDARY_SCAN_FACTOR * read:
            logger.debug(
                "Surfacing: dropped-label check over its scan budget "
                "(%d boundary chars > %d x %d source chars, %d cut values); no query",
                cost,
                _BOUNDARY_SCAN_FACTOR,
                read,
                len(wholes),
            )
            return None
        for i in sorted(following):
            boundary = f"{wholes[i]} {following[i]}"
            if contains_sensitive_content(boundary):
                return boundary
        return query

    @staticmethod
    def _whole(value: str) -> str:
        """``value`` as both first-sentence cuts read it, without their length
        cap: each cut is a prefix of it."""
        return value.replace("\n", " ").strip()

    def _heuristic_parts(
        self,
        arguments: dict[str, Any],
        min_words: int,
        wholes: dict[int, str] | None = None,
    ) -> dict[tuple[bool, bool], list[str]]:
        """The query parts of the heuristic route, keyed by which rules are at
        their current form: ``(split_paths, earliest_cut)``. ``(False, False)``
        is the earlier route and ``(True, True)`` today's. The lists differ
        only where a path argument holds ``\\`` or a drive prefix, or where
        the earliest sentence cut replaces the earlier cut of free text;
        every other part is the same string in all four.

        When ``wholes`` is given, it is filled with the index of each part
        whose earliest cut shortened its value, mapped to the whole value
        (``_whole``). The index is the same in all four lists."""
        # Iterate in sorted key order so two identical calls whose arguments
        # were built in a different order produce the same query string (the
        # surfacing cache is keyed on that string, and a stable query keeps the
        # cooldown/dedup heuristics consistent).
        # One row per part: (rule, earlier form, current form), where rule is
        # "path", "cut", or "" for a part neither rule changes.
        rows: list[tuple[str, str, str]] = []

        for key, value in sorted(arguments.items()):
            if key.startswith("_"):
                continue
            if isinstance(value, str) and len(value) > 2 and not self._is_identifier(value):
                # Tokenize file paths and Grep/Glob patterns into meaningful
                # words; otherwise keep the first sentence of free text.
                if key in _PATH_KEYS and ("/" in value or "\\" in value) and " " not in value:
                    old = self._tokenize_path_legacy(value)
                    # The two tokenizers differ only on ``\`` and a drive prefix.
                    if "\\" in value or _DRIVE_PREFIX_RE.match(value):
                        rows.append(("path", old, self._tokenize_path(value)))
                    else:
                        rows.append(("", old, old))
                    continue
                if key in _PATTERN_KEYS:
                    part = self._tokenize_pattern(value)
                else:
                    cut, earlier = self._first_sentence(value, max_chars=200, min_words=min_words)
                    if wholes is not None and (whole := self._whole(value)) != cut:
                        wholes[len(rows)] = whole
                    rows.append(("cut", earlier, cut))
                    continue
            elif (
                key in _SEMANTIC_KEYS
                and isinstance(value, (str, int, float))
                and not isinstance(value, bool)
            ):
                # Short strings (<= 2 chars) and numbers still count; containers
                # are skipped so a nested dict or list is never stringified.
                part = str(value)
                if self._is_identifier(part):
                    continue
            else:
                continue
            rows.append(("", part, part))
        return {
            (split, cut): [
                current if (rule == "path" and split) or (rule == "cut" and cut) else earlier
                for rule, earlier, current in rows
            ]
            for split in (False, True)
            for cut in (False, True)
        }

    @staticmethod
    def _assemble(parts: list[str], tool: str, config: SurfacingConfig) -> str | None:
        """Join the heuristic route's parts into its query, or ``None`` below
        ``min_query_tokens``. Pads with the tool name in a new list; ``parts``
        is never changed, so a caller can still compare it."""
        # Proxied (non-builtin) tools only — native-tool calls return from
        # ``_extract_builtin`` above and are never padded, because a bare
        # ``Bash`` / ``Read`` token only adds tool-name noise to the search.
        # Fall back to the tool name when the extracted args alone do not clear
        # ``min_query_tokens`` — not only when ``parts`` is empty. KR-4.2: a
        # short-but-non-empty extraction (e.g. ``/etc/hosts`` → "etc hosts",
        # 2 tokens < 3) otherwise returned None below and surfacing never fired,
        # even though appending the tool-name token(s) would clear the floor.
        # The empty-parts case is subsumed (``"".split()`` → 0 tokens, always
        # below ``min_query_tokens`` which is validated ``gt=0``), and the
        # append runs after the deterministic sorted loop so ordering is stable.
        # Not strictly free: a marginal query now consumes a rate-limit /
        # cooldown slot, and a large ``min_query_tokens`` widens how often the
        # tool name dilutes the args — tune it there if this gets noisy.
        query = " ".join(ContextExtractor._padded(parts, tool, config)).strip()
        if len(query.split()) < config.min_query_tokens:
            return None
        return query

    @staticmethod
    def _padded(parts: list[str], tool: str, config: SurfacingConfig) -> list[str]:
        """``parts`` as ``_assemble`` joins them: with the tool name appended
        when they alone are below ``min_query_tokens``."""
        if len(" ".join(parts).split()) < config.min_query_tokens:
            return [*parts, tool.replace("_", " ")]
        return parts

    def _extract_builtin(
        self,
        arguments: dict[str, Any],
        config: SurfacingConfig,
        cwd: str | None,
        *,
        check_dropped_label: bool = True,
    ) -> str | None:
        """Query for a native-tool hook call (Bash, Read, Grep, …).

        ``check_dropped_label=False`` skips ``_dropped_label_refusal``, for a
        caller that already refuses the call whenever it yields a query.

        Sensitive input is checked on the raw values, not on what the lossy
        transforms below make of them: tokenizing ``?api_key=…`` into
        ``api key …`` would hide it from the engine's only privacy check,
        which skips a sensitive query instead of sending it. When the call
        would yield a query at all, the raw values are returned in its place,
        in sorted-key order so the engine's digest of them does not depend on
        argument order. A call that would yield none still yields none, so a
        secret does not turn a command without retrieval intent into one.
        """
        items = sorted((k, v) for k, v in arguments.items() if not k.startswith("_"))
        # Every value a transform below reads, in the form it reads it: an
        # argv-style command is scanned joined, exactly as it is tokenized.
        raw: list[str] = []
        for k, v in items:
            if isinstance(v, str):
                raw.append(v)
            elif k in _COMMAND_KEYS and isinstance(v, list):
                raw.append(self._join_argv(v))
        sensitive = any(contains_sensitive_content(v) for v in raw)

        lead: list[str] = []
        parts: list[str] = []
        # Index in ``lead`` / ``parts`` → the longer cut ``_first_sentence`` gave up.
        legacy_lead: dict[int, str] = {}
        legacy_parts: dict[int, str] = {}
        # Index in ``lead`` / ``parts`` → the whole value a cut shortened.
        whole_lead: dict[int, str] = {}
        whole_parts: dict[int, str] = {}
        saw_command = False
        command_contributed = False
        # Whether anything other than a path argument added tokens.
        non_path_tokens = False
        for key, value in items:
            if key in _COMMAND_KEYS and isinstance(value, (str, list)):
                saw_command = True
                text = value if isinstance(value, str) else self._join_argv(value)
                tokens = self._command_tokens(text, cwd)
                if tokens is not None:
                    command_contributed = True
                    # One part per argument, as on the proxied route, so
                    # ``_dropped_label_refusal`` sees all of it as the text
                    # after a dropped label. The query string is the same.
                    if tokens:
                        parts.append(" ".join(tokens))
                continue
            if key == "description" and isinstance(value, str):
                if value.strip():
                    cut, earlier = self._first_sentence(
                        value, max_chars=200, min_words=config.min_query_tokens
                    )
                    if cut != earlier:
                        legacy_lead[len(lead)] = earlier
                    if (whole := self._whole(value)) != cut:
                        whole_lead[len(lead)] = whole
                    lead.append(cut)
                continue
            if key in _PATH_KEYS and isinstance(value, str):
                # Every path argument, with or without a slash or a space:
                # the tokenizer is also where scratchpad paths are dropped.
                if path_tokens := self._builtin_path_tokens(value, cwd, broad=False):
                    parts.append(" ".join(path_tokens))
                continue
            before = len(parts)
            if isinstance(value, str) and len(value) > 2 and not self._is_identifier(value):
                if key in _PATTERN_KEYS:
                    parts.append(self._tokenize_pattern(value))
                else:
                    cut, earlier = self._first_sentence(
                        value, max_chars=200, min_words=config.min_query_tokens
                    )
                    if cut != earlier:
                        legacy_parts[len(parts)] = earlier
                    if (whole := self._whole(value)) != cut:
                        whole_parts[len(parts)] = whole
                    parts.append(cut)
            elif (
                key in _SEMANTIC_KEYS
                and isinstance(value, (str, int, float))
                and not isinstance(value, bool)
            ):
                val_str = str(value)
                if not self._is_identifier(val_str):
                    parts.append(val_str)
            if any(p.split() for p in parts[before:]):
                non_path_tokens = True

        # A command whose every segment is ``cd``, inline Python or a
        # scratchpad read has no retrieval intent, and its description does
        # not rescue it: Claude Code attaches one to every Bash call.
        if saw_command and not command_contributed:
            return None
        query = " ".join([*lead, *parts]).strip()
        # A query made only of path tokens (a Read of ``tests/test_server_tools.py``
        # → ``server tools``) needs one token fewer: its tokens are already
        # stripped of ids, extensions and structural directories, and no
        # tool-name padding is added. Replayed over a month of Reads, such
        # two-token queries retrieved chunks as often as longer ones.
        floor = config.min_query_tokens
        if not saw_command and not lead and not non_path_tokens:
            floor = max(1, floor - 1)
        if len(query.split()) < floor:
            return None
        if sensitive:
            return " ".join(v.strip() for v in raw if v.strip())
        if legacy_lead or legacy_parts:
            earlier = " ".join(
                [*self._swap_in(lead, legacy_lead), *self._swap_in(parts, legacy_parts)]
            ).strip()
            query = self._keep_refusal(query, earlier)
        wholes = {**whole_lead, **{len(lead) + i: w for i, w in whole_parts.items()}}
        if not check_dropped_label:
            return query
        return self._dropped_label_refusal(query, [*lead, *parts], wholes)

    @staticmethod
    def _swap_in(parts: list[str], legacy: dict[int, str]) -> list[str]:
        """``parts`` with each sentence at the longer cut it replaced."""
        return [legacy.get(i, part) for i, part in enumerate(parts)]

    @staticmethod
    def _keep_refusal(query: str, earlier: str) -> str:
        """``earlier`` when it is sensitive, else ``query``.

        ``earlier`` is the query the longer sentence cuts give, which is what
        extraction returned before the earliest-end cut. A shorter cut can drop
        a credential label whose value is another argument (``… password`` and
        ``=…``), and the per-value raw scan does not see the pair. Returning
        the earlier query keeps the engine's refusal of such a call. It clears
        the token floor whenever ``query`` does: each longer cut has at least
        the tokens of the cut it replaced. A label that the earlier cut drops
        too is ``_dropped_label_refusal``'s, which runs after this.
        """
        return earlier if contains_sensitive_content(earlier) else query

    @staticmethod
    def _join_argv(argv: list[Any]) -> str:
        """An argv-style command as shell text, each element quoted as needed,
        so ``["python3", "-c", "a; b"]`` keeps its program in one quoted word."""
        return shlex.join(str(a) for a in argv)

    @classmethod
    def _command_tokens(cls, command: str, cwd: str | None) -> list[str] | None:
        """Meaningful tokens of a shell command; ``None`` if no segment contributes.

        Heredoc bodies are cut off unread. Each ``;`` / ``&&`` / ``||`` / ``|``
        / newline segment is classified on its own, so a scratchpad read or
        inline script next to a real command does not discard the real one.
        """
        contributed = False
        tokens: list[str] = []
        head = _INLINE_CODE_RE.sub(r"\1''", command[:_MAX_COMMAND_CHARS].split("<<", 1)[0])
        for segment in _SEGMENT_SPLIT_RE.split(head):
            segment = _LEADING_ASSIGNMENTS_RE.sub("", segment)
            words = segment.split()
            if not words or words[0] == "cd" or _INLINE_PYTHON_RE.match(segment):
                continue
            # Scratchpad classification sees every path in the segment —
            # inside a flag (``--file=/tmp/patterns.txt``) or a redirection
            # (``</tmp/build.log``, ``> /tmp/out.txt``) — before either is
            # dropped below. This matches the replay's class definition.
            if any(
                cls._is_scratch_path(m.group(0), cwd, broad=True)
                for m in _PATH_TOKEN_RE.finditer(segment)
            ):
                continue
            segment = _REDIRECT_RE.sub(" ", _FD_DUP_RE.sub(" ", segment))
            seg_tokens: list[str] = []
            for word in segment.split():
                # Quotes are stripped, not rejected: a quoted search term
                # (``grep -rn "SurfacingConfig"``) is often the topic itself.
                bare = word.strip("'\"(),")
                if not bare or bare.startswith("-") or _SHELL_TEMP_DIR_WORD_RE.match(word):
                    continue
                match = _PATH_TOKEN_RE.search(bare)
                path = match.group(0) if match else (bare if _BARE_FILE_RE.match(bare) else None)
                if path is not None:
                    seg_tokens.extend(cls._builtin_path_tokens(path, cwd, broad=True))
                elif _WORD_RE.match(bare) and bare.lower() not in _SHELL_NOISE_WORDS:
                    seg_tokens.append(bare)
            contributed = True
            tokens.extend(seg_tokens)
        return tokens if contributed else None

    @staticmethod
    def _is_scratch_path(path: str, cwd: str | None, *, broad: bool) -> bool:
        """A temp-directory path, unless it lies inside the call's ``cwd``:
        a repository checked out under ``/tmp`` is the work, not a scratchpad.

        ``broad`` (shell commands) counts every temp root; otherwise (path
        arguments) only Claude Code's temp root and ``$TMPDIR`` count, so a
        repository under ``/tmp`` read from another ``cwd`` is tokenized (and
        still subject to ``min_query_tokens``).
        """
        p = path.replace("\\", "/")
        if broad:
            if not p.startswith(_SCRATCH_PREFIXES):
                return False
        elif not (
            p.startswith(_ARG_SCRATCH_PREFIXES)
            or _CLAUDE_TEMP_ROOT_RE.match(p)
            or _ARG_VAR_FOLDERS_RE.match(p)
        ):
            return False
        if cwd:
            root = cwd.replace("\\", "/").rstrip("/")
            if p == root or p.startswith(root + "/"):
                return False
        return True

    @classmethod
    def _builtin_path_tokens(cls, path: str, cwd: str | None, *, broad: bool) -> list[str]:
        """Tokens of a path seen in a native-tool call, in path order.

        ``broad`` selects the scratchpad rule (see :meth:`_is_scratch_path`).
        Relative to ``cwd`` when under it; otherwise without a temp-root
        (``/tmp/``, ``/private/tmp/``) or home prefix.
        Scratchpad paths, ``$VAR`` / ``~`` segments, id-like segments (uuid,
        long hex, 8-hex), a small structural stop-list and the file extension
        carry no topic and are dropped: ``src/memtomem_stm/surfacing/context_extractor.py`` becomes
        ``memtomem stm surfacing context extractor``.
        """
        p = path.strip().replace("\\", "/")
        if not broad and p:
            # The narrow rule matches exact components, so a path argument is
            # read in canonical form first: ``/tmp//claude-501/x`` and
            # ``/private/tmp/./claude-501/x`` are the scratchpad too.
            # ``PurePosixPath`` collapses repeated separators and ``.``
            # segments but leaves ``..`` alone, since resolving it lexically
            # can name a different file under a symlink. ``cwd`` gets the same
            # form, or a path inside a ``…/./repo`` checkout would no longer
            # match it.
            p = str(PurePosixPath(p))
            if cwd:
                cwd = str(PurePosixPath(cwd.replace("\\", "/")))
        if cls._is_scratch_path(p, cwd, broad=broad):
            return []
        relative = False
        if cwd:
            root = cwd.replace("\\", "/").rstrip("/")
            if p == root:
                p, relative = "", True
            elif p.startswith(root + "/"):
                p, relative = p[len(root) + 1 :], True
        # The temp root is read off the path as given, never off a remainder:
        # ``/repo//tmp/x`` under cwd ``/repo`` leaves ``/tmp/x``, which is not
        # a temp path, and stripping it would drop a real ``tmp`` segment.
        if not relative and _TEMP_ROOT_RE.match(p):
            p = _TEMP_ROOT_RE.sub("", p, count=1)
        else:
            p = _HOME_PREFIX_RE.sub("", p)
        segments = [s for s in p.split("/") if s]
        tokens: list[str] = []
        for i, seg in enumerate(segments):
            if seg.startswith(("$", "~")):
                continue
            if i == len(segments) - 1 and "." in seg.lstrip("."):
                seg = seg.rsplit(".", 1)[0]
            # Checked on the stem, so ``<uuid>.json`` is an identifier too.
            if _UUID_RE.match(seg) or _HEX_RE.match(seg) or _HEX8_RE.match(seg):
                continue
            for t in re.split(r"[._\-\s]+", seg):
                if len(t) <= 1 or t.isdigit() or _HEX8_RE.match(t):
                    continue
                if t.lower() in _PATH_STOP_TOKENS:
                    continue
                tokens.append(t)
        return tokens

    @staticmethod
    def _validate_query(query: str, config: SurfacingConfig, server: str, tool: str) -> str | None:
        normalized = query.strip()
        # Sensitive queries are returned as they are: the engine recognizes
        # them by their text and skips the call, recording only a digest.
        if contains_sensitive_content(normalized):
            return normalized
        if len(normalized.split()) < config.min_query_tokens:
            return None
        return normalized

    def _apply_template(
        self,
        template: str,
        server: str,
        tool: str,
        arguments: dict[str, Any],
    ) -> str | None:
        """Render ``template``, or return ``None`` when ``str()`` of an
        argument it names raises ``RecursionError``.

        A value is rendered only when its placeholder occurs in the template
        as substituted so far, so an argument the template does not name is
        never stringified. ``str()`` of a list nested past the interpreter's
        recursion limit raises ``RecursionError``, at a depth that varies by
        platform and Python version; such a template yields no query rather
        than a partial one whose meaning would silently differ.
        """
        result = template.replace("{tool_name}", tool).replace("{server}", server)
        for key, value in arguments.items():
            placeholder = f"{{arg.{key}}}"
            if placeholder not in result:
                continue
            try:
                rendered = str(value)
            except RecursionError:
                return None
            result = result.replace(placeholder, rendered)
        return result.strip()

    @staticmethod
    def _is_identifier(value: str) -> bool:
        if _UUID_RE.match(value):
            return True
        if _HEX_RE.match(value):
            return True
        if value.lower() in ("true", "false", "null", "none"):
            return True
        return False

    @staticmethod
    def _tokenize_path(path: str) -> str:
        """Convert a file path into space-separated meaningful tokens.

        /src/auth/jwt_handler.py → "src auth jwt handler py"
        C:\\src\\auth\\jwt_handler.py → "src auth jwt handler py"

        Splits on ``/ \\ . _ -`` and drops one leading drive prefix before a
        separator (``C:\\``, ``C:/``; ``C:src`` keeps it). A literal ``\\``
        in a POSIX filename is a separator too: ``/src/a\\b`` → ``src``.
        """
        path = _DRIVE_PREFIX_RE.sub("", path, count=1)
        parts = re.split(r"[/\\._\-]+", path.strip("/\\"))
        tokens = [p for p in parts if len(p) > 1 and not p.isdigit()]
        return " ".join(tokens)

    @staticmethod
    def _tokenize_path_legacy(path: str) -> str:
        """The path tokenizer before ``\\`` was a separator. The heuristic
        route builds the queries with the earlier path form with it for the
        privacy fallback (see ``extract_query``), and reuses its output as the
        current part for a path with no ``\\`` and no drive prefix, where both
        agree."""
        # Strip leading slashes and split by / . _ -
        parts = re.split(r"[/._\-]+", path.strip("/"))
        # Filter out empty, very short, or purely numeric parts
        tokens = [p for p in parts if len(p) > 1 and not p.isdigit()]
        return " ".join(tokens)

    @staticmethod
    def _tokenize_pattern(pattern: str) -> str:
        """Convert a Grep/Glob pattern into space-separated searchable words.

        Splits on regex/glob metacharacters and separators so a pattern like
        ``auth.*token`` or ``**/*.jwt_handler.py`` yields real terms
        (``auth token`` / ``jwt handler py``) instead of one opaque token that
        trips ``min_query_tokens`` and suppresses surfacing. Drops empty,
        single-char, and purely numeric fragments; Unicode word characters
        (e.g. Hangul) are preserved.
        """
        parts = re.split(r"[\W_]+", pattern)
        tokens = [p for p in parts if len(p) > 1 and not p.isdigit()]
        return " ".join(tokens)

    @staticmethod
    def _first_sentence(text: str, max_chars: int = 200, *, min_words: int) -> tuple[str, str]:
        """Return ``(cut, legacy)``: the first sentence of ``text`` for a query.

        ``cut`` ends at the earliest ``. ``, ``! `` or ``? `` that starts in
        ``(0, max_chars)``, when that sentence has at least ``min_words``
        tokens. Otherwise it is ``legacy``, the earlier rule: the first
        delimiter in ``_SENTENCE_ENDS`` order whose first occurrence starts
        there, else the first ``max_chars`` characters. A sentence too short
        to be a query by itself must not turn a call that yields a query into
        one that does not, so ``cut`` is never shorter than the floor unless
        ``legacy`` is too. ``cut`` is always a prefix of ``legacy``; callers
        use ``legacy`` to keep the privacy decision the longer text gave.
        """
        text = text[: max_chars * 2].replace("\n", " ").strip()
        first = next((i for d in _SENTENCE_ENDS if 0 < (i := text.find(d)) < max_chars), None)
        legacy = text[: first + 1] if first is not None else text[:max_chars]
        # Searched from index 1, so a delimiter at index 0 (". Run the
        # tests. …") does not hide a later one of the same kind.
        earliest = min(
            (i for d in _SENTENCE_ENDS if 0 < (i := text.find(d, 1)) < max_chars), default=None
        )
        if earliest is not None and len(text[: earliest + 1].split()) >= min_words:
            return text[: earliest + 1], legacy
        return legacy, legacy
