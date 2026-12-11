from app.consistency import contradicts, find_inconsistencies, inconsistency_warning
from app.domain import Status, Topic, TopicMatch


def match(status, reason, overridden=False, text="Etapas de la traducción"):
    return TopicMatch(target=Topic(index=1, text=text), status=status, reason=reason, overridden=overridden)


def test_flags_a_missing_topic_whose_reason_admits_a_related_one():
    reason = "El origen menciona compiladores e intérpretes, pero no detalla las etapas de la traducción."
    assert contradicts(match(Status.missing, reason))


def test_flags_a_covered_topic_whose_reason_admits_a_gap():
    reason = "El origen diferencia lenguajes de alto y bajo nivel, pero no de manera exhaustiva."
    assert contradicts(match(Status.covered, reason))


def test_accepts_reasons_that_agree_with_the_status():
    assert not contradicts(match(Status.missing, "El origen no menciona la memoria heap."))
    assert not contradicts(match(Status.partial, "El origen menciona compiladores, pero no las etapas."))
    assert not contradicts(match(Status.covered, "El origen trata variables y constantes."))


def test_trusts_the_professor_once_a_status_was_changed():
    assert not contradicts(match(Status.missing, "Trata parte, pero no todo.", overridden=True))


def test_numbers_the_topics_in_report_order():
    matches = [match(Status.partial, "ok"), match(Status.missing, "Trata parte, pero no todo.")]
    assert [item.number for item in find_inconsistencies(matches)] == [2]


def test_the_warning_names_a_few_topics_and_counts_the_rest():
    matches = [match(Status.missing, "Trata parte, pero no todo.", text=f"Tema {n}") for n in range(1, 8)]
    warning = inconsistency_warning(find_inconsistencies(matches))
    assert warning.startswith("En 7 temas")
    assert "«Tema 5»" in warning and "«Tema 6»" not in warning and "y 2 más" in warning
    assert inconsistency_warning([]) is None
