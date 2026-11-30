"""The VERIFY phase of the harness: an answer is accepted only if the tools' data supports it.

Checks, all on plain text and all failing safe (a rejected answer becomes the template answer):
  1. every run or control ID the answer writes was returned by a tool;
  2. every number the answer writes appears in a tool result (negative numbers by absolute value);
  3. the answer states at least one such fact (an ID or a number): a vague answer proves nothing;
  4. its wording does not contradict the sign of a score change a tool returned (a lower risk score
     is not "worse").
The checks look at IDs, numbers and direction words, not at the truth of every sentence.
"""

import re

from vendorguard.harness.tools import ToolBox
from vendorguard.models.outputs import AskOutput
from vendorguard.verification.answer_guard import CONTROL_ID, RUN_ID, check_answer
from vendorguard.verification.text_normalize import normalize_text

NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w])")
WORSE = re.compile(r"\b(worse|worsen\w*|higher|increas\w*|rose|rising|deteriorat\w*)\b")
BETTER = re.compile(r"\b(better|improv\w*|lower|decreas\w*|dropp\w*|fell|reduc\w*)\b")


def _numbers(text: str) -> set[str]:
    """Numbers written in ``text``, outside IDs, as plain strings (``6.40`` -> ``6.4``)."""
    bare = CONTROL_ID.sub(" ", RUN_ID.sub(" ", text))
    return {f"{float(n):g}" for n in NUMBER.findall(bare)}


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
    return problems


__all__ = ["verify_answer"]
