"""Pay masking and word add/remove helpers used by ml.salary.analysis."""

from ml.salary.wordtests import add_word, has_word, leaks_pay, mask_pay, remove_word

GREENHOUSE_STYLE = """About the role
You will build RAG pipelines in Python.
Compensation
The base salary range for this role is listed below.
$192,000—$256,000 USD
We also offer equity and an annual bonus.
You know SQL and Kubernetes."""


def test_mask_pay_drops_every_pay_line_and_keeps_the_rest():
    masked = mask_pay(GREENHOUSE_STYLE)
    assert "192" not in masked and "$" not in masked
    assert "Compensation" not in masked and "equity" not in masked
    assert "You will build RAG pipelines in Python." in masked
    assert "You know SQL and Kubernetes." in masked
    assert not leaks_pay(masked)


def test_mask_pay_scrubs_bare_amounts_and_handles_none():
    assert not leaks_pay(mask_pay("Team of 12. Range is 150k to 180,000 depending on level."))
    assert "12" in mask_pay("Team of 12 engineers.")
    assert mask_pay(None) == ""


def test_has_word_respects_token_edges_and_plurals():
    assert has_word("Experience with RAG systems", "rag")
    assert not has_word("drag and drop", "rag")
    assert has_word("Fine-tune LLMs", "LLM")
    assert has_word("Modern C++ and Rust", "C++")
    assert not has_word("C and Rust", "C++")
    assert has_word("Senior Machine  Learning Engineer", "machine learning")


def test_remove_and_add_word():
    assert remove_word("Senior Data Engineer", "senior") == "Data Engineer"
    assert remove_word("Build LLMs and RAG", "llm") == "Build and RAG"
    assert add_word("Data Engineer", "Senior", where="start") == "Senior Data Engineer"
    assert add_word("Knows Python.", "RAG") == "Knows Python. RAG"
    assert has_word(add_word("x", "PhD"), "phd")
