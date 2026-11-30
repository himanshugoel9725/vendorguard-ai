"""The VERIFY phase of the harness: an answer is accepted only if the tools' data supports it.

Checks, all on plain text and all failing safe (a rejected answer becomes the template answer):
  1. every run or control ID the answer writes was returned by a tool;
  2. every number the answer writes appears in a tool result (negative numbers by absolute value);
  3. the answer states at least one such fact (an ID or a number): a vague answer proves nothing;
  4. its wording does not contradict the sign of a score change a tool returned (a lower risk score
     is not "worse");
  5. the role it gives a control ("resolved", "new gap", "not met", "met"), read from the words just
     before the control ID, matches what the tools said about that control.
The checks look at IDs, numbers and direction words, not at the truth of every sentence.
"""

import re

from vendorguard.harness.tools import ToolBox
from vendorguard.models.outputs import AskOutput
from vendorguard.verification.answer_guard import CONTROL_ID, RUN_ID, check_answer
from vendorguard.verification.text_normalize import normalize_text

NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w])")
WORSE = re.compile(r"\b(worse|worsen\w*|higher|increas\w*|rose|rising|deteriorat\w*)\b")
ROLES = (  # (role, pattern); specific roles decide first, general ones only if none is present
    ("resolved", re.compile(r"resol\w*|fixed|closed|remediat\w*")),
    ("new", re.compile(r"\bnew(?:ly)?\b")),
)
GENERAL = (
    ("gap", re.compile(r"gap\w*|not met|unmet|missing|fail\w*")),
    ("met", re.compile(r"(?<!not )\bmet\b|compliant|satisf\w*")),
)
LIST_GLUE = re.compile(r"[\s,&]*(?:and)?[\s,&]*")  # what may sit between two IDs of one list
BETTER = re.compile(r"\b(better|improv\w*|lower|decreas\w*|dropp\w*|fell|reduc\w*)\b")


def _numbers(text: str) -> set[str]:
    """Numbers written in ``text``, outside IDs, as plain strings (``6.40`` -> ``6.4``)."""
    bare = CONTROL_ID.sub(" ", RUN_ID.sub(" ", text))
    return {f"{float(n):g}" for n in NUMBER.findall(bare)}


def _lists(sentence: str) -> list[list[re.Match[str]]]:
    """The control IDs of a sentence, grouped into lists ("A-01, B-02 and C-03")."""
    groups: list[list[re.Match[str]]] = []
    for m in CONTROL_ID.finditer(sentence):
        if groups and LIST_GLUE.fullmatch(sentence[groups[-1][-1].end() : m.start()]):
            groups[-1].append(m)
        else:
            groups.append([m])
    return groups


def _nearest(groups: list[list[re.Match[str]]], start: int, end: int) -> int:
    """Index of the ID list closest to the span ``start:end`` (a role word), either side."""

    def gap(g: list[re.Match[str]]) -> int:
        return min(max(m.start() - end, start - m.end(), 0) for m in g)

    return min(range(len(groups)), key=lambda i: (gap(groups[i]), i))


def _role_problems(norm: str, box: ToolBox) -> list[str]:
    """Each role word ("resolved", "new", "gap", "met") belongs to the nearest list of IDs; every
    ID of that list must have that role in the tools' data. Specific words win over general ones."""
    allowed = {
        "resolved": box.resolved_gaps,
        "new": box.new_gaps,
        "gap": box.gaps | box.new_gaps,
        "met": box.met,
    }
    problems: list[str] = []
    for sentence in re.split(r"[.;!?\n]", RUN_ID.sub(" ", norm)):
        groups = _lists(sentence)
        if not groups:
            continue
        specific: list[set[str]] = [set() for _ in groups]
        general: list[set[str]] = [set() for _ in groups]
        for table, found in ((ROLES, specific), (GENERAL, general)):
            for role, pattern in table:
                for m in pattern.finditer(sentence):
                    found[_nearest(groups, m.start(), m.end())].add(role)
        for group, spec, gen in zip(groups, specific, general, strict=True):
            for m in group:
                problems += [
                    f"{m.group(0)} is called {r} but the tools do not show that"
                    for r in sorted(spec or gen)
                    if m.group(0) not in allowed[r]
                ]
    return problems


def verify_answer(text: str, box: ToolBox) -> list[str]:
    """The problems found in ``text`` (empty list = accepted)."""
    norm = normalize_text(text)
    runs = set(RUN_ID.findall(norm))
    controls = set(CONTROL_ID.findall(RUN_ID.sub(" ", norm)))
    claimed = AskOutput(text=text, cited_run_ids=sorted(runs), cited_control_ids=sorted(controls))
    problems = check_answer(claimed, box.seen_run_ids, box.seen_control_ids)
    numbers = _numbers(norm)
    problems += [f"number {n} is not in a tool result" for n in sorted(numbers - box.seen_numbers)]
    if not (runs or controls or numbers):
        problems.append("the answer states no fact from the tools")
    delta = box.score_delta
    if delta is not None and delta < 0 and WORSE.search(norm):
        problems.append("the answer says worse but the risk score went down")
    if delta is not None and delta > 0 and BETTER.search(norm):
        problems.append("the answer says better but the risk score went up")
    return problems + _role_problems(norm, box)


__all__ = ["verify_answer"]
