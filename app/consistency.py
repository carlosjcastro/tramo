import re
from dataclasses import dataclass

from app.domain import Status, TopicMatch

SHOWN_TOPICS = 5
GAP = re.compile(r"\b(?:pero|aunque|sin embargo,?)\s+no\b", re.IGNORECASE)
INCONSISTENT_WARNING = (
    "En {count} temas la explicación de la IA describe una coincidencia parcial con el origen, aunque el estado "
    "asignado es sin evidencia o cubierto: {topics}. Revisá si corresponde parcial."
)


@dataclass(frozen=True)
class Inconsistency:
    number: int
    topic: str
    status: Status
    reason: str


def describes_a_gap(reason: str) -> bool:
    return bool(GAP.search(reason))


def contradicts(match: TopicMatch) -> bool:
    if match.overridden or not describes_a_gap(match.reason):
        return False
    return match.status in (Status.missing, Status.covered)


def find_inconsistencies(matches: list[TopicMatch]) -> list[Inconsistency]:
    return [
        Inconsistency(number, match.target.text, match.status, match.reason)
        for number, match in enumerate(matches, 1)
        if contradicts(match)
    ]


def inconsistency_warning(found: list[Inconsistency]) -> str | None:
    if not found:
        return None
    names = [f"«{item.topic}»" for item in found[:SHOWN_TOPICS]]
    hidden = len(found) - len(names)
    topics = ", ".join(names) + (f" y {hidden} más" if hidden else "")
    return INCONSISTENT_WARNING.format(count=len(found), topics=topics)
