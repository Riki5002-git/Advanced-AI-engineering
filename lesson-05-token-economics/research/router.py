"""Model routing: which model answers which question.

Two strategies (research/configs.py chooses between them):

- route(question): a router. Decides BEFORE running, from the question alone, and runs one model.
  It may not look at the dataset's metadata (category, answerable): in production nobody labels the questions.
- needs_escalation(result): a cascade. The cheap model answers first; cheap checks in code decide whether the answer
  is good enough, and if not, the same question runs again on the stronger model. A cascade pays twice for every
  question it escalates, so the checks must be cheap and must not escalate too often.

The checks may use what the run recorded (result["citations"], result["fetched"], result["report"]), never the
expected answer: in production there is none.
"""
import re

from research.corpus import corpus
from research.llm import GAP, split_parts
from research.pricing import HAIKU, SONNET


def route(question: str) -> str:
    """Returns the model for this question: HAIKU for questions a small model handles well, SONNET otherwise.
    Start by running the all-Haiku configuration (python bench.py --config haiku) and reading, per category,
    where Haiku fails. Then write rules that send those questions to Sonnet. Look at the questions themselves
    (evals/tasks.jsonl): what do the hard ones have in common?"""
    comparison = re.search(r"בין|לעומת|מול|הבדל|ההבדל|שונה|השתנה|השוואה", question)
    volatile = re.search(r"מחיר|עולה|עלות|דמי|תוספת|אחריות|בתוקף|פעיל|קריאת שירות|חדש|היום", question)
    if len(split_parts(question)) > 1 or comparison or volatile:
        return SONNET
    return HAIKU


def needs_escalation(result: dict) -> tuple[bool, str]:
    """After the cheap model answered: should the question run again on the stronger model?
    Returns (True/False, the reason). Used by the "cascade" configuration (step 3b)."""
    fetched = set(result["fetched"])
    for citation in result["citations"]:
        doc_id = citation["doc_id"]
        doc = corpus().docs.get(doc_id)
        if doc is None or doc_id not in fetched:
            return True, f"citation not fetched or unknown: {doc_id}"
        if doc.status == "superseded":
            return True, f"citation is superseded: {doc_id}"

    answer = result["report"].partition("\n\nמקורות:")[0]
    claim_count = len(re.findall(r"\[\d+\]\.", answer))
    part_count = len(split_parts(result["question"]))
    if claim_count < part_count:
        return True, f"too few cited claims: {claim_count} for {part_count} question parts"
    return False, ""
