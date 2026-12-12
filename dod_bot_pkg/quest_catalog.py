"""Help-Derived Quest Catalog, Rating Scale, Smart Quest Selection & Riddle Solver.

Python 3.10+ stdlib only. All game commands route strictly through CommandGate.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_quest_catalog")

MAX_RIDDLE_ATTEMPTS = 3
SUPPORTED_PUZZLE_TYPES = frozenset({"none", "riddle", "hidden_discovery"})

CHRONICLE_BANNER_RE = re.compile(
    r"^\s*[|*#:+=\-\[\]│║~]*\s*The\s+chronicles\s+of\s+the\s+DoD(?:\.\.\.|…)?\s*(.*)$",
    re.IGNORECASE,
)
PURE_BORDER_LINE_RE = re.compile(r"^\s*[+|*#=\-~│║┌┐└┘├┤┬┴┼\[\]\s]{2,}\s*$")
LABEL_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 /'_-]{1,35}?)\s*:\s*(.+?)\s*$")
FIRST_INT_RE = re.compile(r"(\d+)")

CORE_LABEL_ALIASES: dict[str, str] = {
    "suggested level": "suggested_level",
    "recommended level": "suggested_level",
    "rec level": "suggested_level",
    "level": "suggested_level",
    "difficulty": "difficulty",
    "quest points": "quest_points_rating",
    "quest point": "quest_points_rating",
    "qp": "quest_points_rating",
    "mobiles": "mobiles_rating",
    "mobile": "mobiles_rating",
    "mobs": "mobiles_rating",
    "combat": "mobiles_rating",
    "puzzle": "puzzle_rating",
    "puzzles": "puzzle_rating",
    "overall": "overall_rating",
    "equipment": "equipment_rating",
    "eq": "equipment_rating",
    "gear": "equipment_rating",
}

NON_QUEST_HELP_LABELS = frozenset(
    {"syntax", "see also", "related", "example", "examples", "usage", "note", "notes"}
)

RATING_LABELS = frozenset(
    {
        "difficulty",
        "quest points",
        "quest point",
        "qp",
        "mobiles",
        "mobile",
        "mobs",
        "combat",
        "puzzle",
        "puzzles",
        "overall",
        "equipment",
        "eq",
        "gear",
        "experience",
        "exp",
        "xp",
        "gold",
        "reward",
        "rewards",
        "danger",
        "traps",
        "magic",
    }
)

# Canonical ordinal rank mapping for rating words seen in DoD/SMAUG quest guides.
KNOWN_RATING_RANKS: dict[str, int] = {
    "none": 0,
    "n/a": 0,
    "trivial": 1,
    "very easy": 1,
    "horrible": 1,
    "terrible": 1,
    "awful": 1,
    "worthless": 1,
    "easy": 2,
    "simple": 2,
    "poor": 2,
    "bad": 2,
    "minimal": 2,
    "low": 2,
    "medium": 3,
    "moderate": 3,
    "fair": 3,
    "average": 3,
    "normal": 3,
    "mediocre": 3,
    "okay": 3,
    "decent": 4,
    "good": 4,
    "nice": 4,
    "challenging": 4,
    "above average": 4,
    "hard": 5,
    "difficult": 5,
    "great": 5,
    "very good": 5,
    "high": 5,
    "tough": 5,
    "excellent": 6,
    "very hard": 6,
    "extreme": 6,
    "awesome": 6,
    "superb": 6,
    "outstanding": 6,
    "amazing": 6,
    "deadly": 6,
    "insane": 7,
    "impossible": 7,
    "legendary": 7,
    "mythic": 7,
    "godly": 7,
}

RIDDLE_SUCCESS_PATTERNS: tuple[str, ...] = (
    "correct",
    "you have solved",
    "you solve",
    "wise answer",
    "well answered",
    "right you are",
    "that is right",
    "riddle is answered",
    "you have answered",
    "completed the quest",
    "quest completed",
    "door opens",
    "gate opens",
    "panel slides open",
    "unlocks",
    "allows you to pass",
    "nods in approval",
    "smiles and says",
    "passes you",
)

RIDDLE_FAILURE_PATTERNS: tuple[str, ...] = (
    "wrong",
    "incorrect",
    "not the answer",
    "nothing happens",
    "shakes his head",
    "shakes her head",
    "shakes its head",
    "frowns",
    "you fail",
    "you failed",
    "guess again",
    "try again",
    "remains locked",
    "silence answers",
    "no effect",
)

SMALL_TITLE_WORDS = frozenset({"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with"})

STOPWORDS_FOR_NOUNS = frozenset(
    {
        # Pronouns / determiners / question words
        "i", "me", "my", "mine", "myself", "you", "your", "yours", "yourself",
        "he", "him", "his", "himself", "she", "her", "hers", "herself",
        "it", "its", "itself", "we", "us", "our", "ours", "ourselves",
        "they", "them", "their", "theirs", "themselves",
        "who", "whom", "whose", "which", "what", "that", "this", "these", "those",
        "a", "an", "the", "some", "any", "no", "none", "every", "each", "all",
        "both", "few", "many", "much", "more", "most", "other", "another", "such",
        "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
        # Prepositions & conjunctions
        "in", "on", "at", "by", "for", "from", "of", "to", "with", "without",
        "within", "into", "onto", "upon", "over", "under", "above", "below",
        "between", "through", "across", "after", "before", "during", "since",
        "until", "while", "and", "or", "but", "nor", "yet", "so", "if", "than",
        "though", "although", "because", "as", "about", "against", "around", "behind",
        "beside", "beyond", "near", "off", "out", "up", "down",
        # Auxiliary / common riddle verbs & adverbs & adjectives
        "am", "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did", "done",
        "can", "could", "will", "would", "shall", "should", "may", "might", "must",
        "go", "goes", "gone", "went", "come", "comes", "came",
        "see", "sees", "saw", "seen", "look", "looks", "looked",
        "make", "makes", "made", "take", "takes", "took", "taken",
        "give", "gives", "gave", "given", "get", "gets", "got",
        "say", "says", "said", "tell", "tells", "told", "ask", "asks", "asked",
        "speak", "speaks", "spoke", "hear", "hears", "heard",
        "know", "knows", "knew", "think", "thinks", "thought",
        "live", "lives", "lived", "die", "dies", "died",
        "walk", "walks", "walked", "run", "runs", "ran", "stand", "stands", "stood",
        "fly", "flies", "flew", "swim", "swims", "swam", "grow", "grows", "grew",
        "eat", "eats", "ate", "drink", "drinks", "drank", "burn", "burns",
        "open", "opens", "close", "closes", "hold", "holds", "held",
        "keep", "keeps", "kept", "bring", "brings", "brought", "carry", "carries",
        "turn", "turns", "move", "moves", "fall", "falls", "fell", "shine", "shines",
        "always", "never", "often", "sometimes", "still", "only", "even", "very",
        "not", "yes", "here", "there", "where", "when", "why", "how",
        "big", "small", "little", "long", "short", "tall", "high", "low",
        "old", "new", "young", "good", "bad", "great", "true", "false",
        "dark", "bright", "cold", "hot", "warm", "cool", "hard", "soft",
        "first", "last", "next", "same", "own", "full", "empty", "alive", "dead",
        "hidden", "invisible", "seen", "silent", "loud", "fast", "slow",
        # Meta words in riddles/prompts
        "riddle", "question", "answer", "puzzle", "guess", "solve", "word", "name",
        "thing", "things", "something", "nothing", "anything", "everything",
        "someone", "anyone", "everyone", "pass", "enter", "touch",
    }
)


def smart_title(text: str) -> str:
    words = text.strip().strip("'").split()
    if not words:
        return ""
    if any(any(c.islower() for c in w) for w in words):
        # Preserve existing mixed casing cleanly
        return " ".join(words)
    out: list[str] = []
    for idx, w in enumerate(words):
        low = w.lower()
        if idx > 0 and low in SMALL_TITLE_WORDS:
            out.append(low)
        else:
            out.append(low.capitalize())
    return " ".join(out)


def infer_rating_rank(word: str) -> tuple[int, bool]:
    low = re.sub(r"\s+", " ", word.strip().lower())
    if low in KNOWN_RATING_RANKS:
        return KNOWN_RATING_RANKS[low], True
    if low.startswith("very ") and low[5:] in KNOWN_RATING_RANKS:
        base = KNOWN_RATING_RANKS[low[5:]]
        return (min(7, base + 1) if base >= 4 else max(1, base - 1)), True
    if low.startswith("extremely ") and low[10:] in KNOWN_RATING_RANKS:
        base = KNOWN_RATING_RANKS[low[10:]]
        return (min(7, base + 1) if base >= 4 else max(1, base - 1)), True
    # Unknown novel word: assign neutral rank 3 and flag is_known_order=False
    return 3, False


def _strip_outer_quotes_and_parens(note: str) -> str:
    s = note.strip()
    while len(s) >= 2:
        if (s[0] == "(" and s[-1] == ")") or (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'"):
            # Only strip matching outer parens if they wrap the whole string cleanly
            if s[0] == "(":
                depth = 0
                wraps_all = True
                for i, ch in enumerate(s):
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                        if depth == 0 and i < len(s) - 1:
                            wraps_all = False
                            break
                if not wraps_all:
                    break
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_rating_and_note(raw_value: str) -> tuple[str, Optional[str]]:
    val = re.sub(r"\s+", " ", raw_value.strip())
    if not val:
        return "", None

    # Check "<word> (<note>)" keeping nested parens like 20(minimum) inside the note
    m_paren = re.match(r'^([A-Za-z0-9/+\- ]{1,30}?)\s*\((.+)\)\s*$', val)
    if m_paren:
        rating = m_paren.group(1).strip()
        note = _strip_outer_quotes_and_parens(m_paren.group(2))
        return rating, note or None

    # Check "<word> "<note>""
    m_quote = re.match(r'^([A-Za-z0-9/+\- ]{1,30}?)\s+"([^"]+)"\s*$', val)
    if m_quote:
        return m_quote.group(1).strip(), m_quote.group(2).strip()

    # Check "<word> - <note>"
    m_dash = re.match(r'^([A-Za-z0-9/+\- ]{1,30}?)\s+-\s+(.+)$', val)
    if m_dash:
        return m_dash.group(1).strip(), _strip_outer_quotes_and_parens(m_dash.group(2)) or None

    return val, None


def classify_puzzle(
    puzzle_rating: Optional[str],
    puzzle_note: Optional[str],
    story_text: str = "",
) -> tuple[str, bool]:
    """Classify puzzle type and whether the bot's solver can handle it."""
    rating_low = (puzzle_rating or "").strip().lower()
    note_low = (puzzle_note or "").strip().lower()
    combined = f"{note_low} {story_text.lower()}"

    if not rating_low or rating_low in ("none", "n/a", "no"):
        if not note_low:
            return "none", True

    if any(tok in note_low for tok in ("riddle", "riddles", "sphinx", "answer a question", "answer the question")):
        return "riddle", True

    # Explicit unsupported puzzle types (maze/chess/cipher/teleporter/timed/sequence/group/etc.)
    unsupported_markers: tuple[tuple[str, str], ...] = (
        ("chess", "chess_puzzle"),
        ("teleporter", "teleporter_maze"),
        ("maze", "maze_puzzle"),
        ("cipher", "cipher_puzzle"),
        ("cryptogram", "cipher_puzzle"),
        ("timed", "timed_sequence"),
        ("simultaneous", "group_puzzle"),
        ("two players", "group_puzzle"),
        ("group puzzle", "group_puzzle"),
        ("musical", "musical_sequence"),
        ("alchemy", "alchemy_puzzle"),
        ("alignment shift", "alignment_puzzle"),
        ("unsolvable", "unsupported_puzzle"),
        ("logic grid", "logic_grid_puzzle"),
        ("runic sequence", "sequence_puzzle"),
        ("combination lock", "combination_puzzle"),
    )
    for marker, ptype in unsupported_markers:
        if marker in note_low:
            return ptype, False

    if any(tok in note_low for tok in ("secret", "hidden", "lever", "search", "crack", "loose")):
        return "hidden_discovery", True

    if "riddle" in combined:
        return "riddle", True

    # If puzzle rating exists and is non-trivial/high without being a known riddle/hidden search, mark conservative
    rank, _ = infer_rating_rank(rating_low) if rating_low else (0, True)
    if rank >= 4 and note_low:
        return "unknown_complex_puzzle", False
    if rank >= 5 and not note_low:
        return "unknown_complex_puzzle", False

    if rating_low in ("none", "n/a", ""):
        return "none", True
    return "hidden_discovery", True


@dataclass
class ParsedCatalogQuest:
    title: str
    keyword: str
    entry_type: str  # 'quest_guide' | 'chronicle'
    story_text: str
    suggested_level: Optional[int]
    difficulty: Optional[str]
    quest_points_rating: Optional[str]
    mobiles_rating: Optional[str]
    puzzle_rating: Optional[str]
    puzzle_note: Optional[str]
    overall_rating: Optional[str]
    equipment_rating: Optional[str]
    equipment_note: Optional[str]
    raw_text: str
    extra_labels: dict[str, str] = field(default_factory=dict)
    ratings_seen: list[tuple[str, str]] = field(default_factory=list)  # (category_label, raw_word)
    puzzle_type: str = "none"
    puzzle_solvable: bool = True


def _strip_box_borders(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^[|*│║\[\]#:]+\s*", "", s)
    s = re.sub(r"\s*[|*│║\[\]#:]+$", "", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_chronicle_entry(keyword: str, body_plain: str) -> Optional[ParsedCatalogQuest]:
    lines = [strip_ansi(l).rstrip("\r") for l in body_plain.splitlines()]
    banner_idx: Optional[int] = None
    title: Optional[str] = None

    for idx, line in enumerate(lines):
        m = CHRONICLE_BANNER_RE.match(line)
        if m:
            banner_idx = idx
            tail = m.group(1)
            cleaned_tail = re.sub(r"^[|*#:+=\-\[\]│║~\s]+", "", tail)
            cleaned_tail = re.sub(r"[|*#:+=\-\[\]│║~\s]+$", "", cleaned_tail).strip()
            title = cleaned_tail or None
            break

    if banner_idx is None:
        return None

    story_lines: list[str] = []
    for idx, line in enumerate(lines):
        if idx == banner_idx:
            continue
        if not line.strip() or PURE_BORDER_LINE_RE.match(line):
            continue
        cleaned = _strip_box_borders(line)
        if not cleaned or PURE_BORDER_LINE_RE.match(cleaned):
            continue
        if title is None:
            # Fallback if banner had no trailing title
            title = cleaned
            continue
        story_lines.append(cleaned)

    resolved_title = title or smart_title(keyword)
    story_text = re.sub(r"\s+", " ", " ".join(story_lines)).strip()
    p_type, p_solv = classify_puzzle(None, None, story_text)
    return ParsedCatalogQuest(
        title=resolved_title,
        keyword=keyword,
        entry_type="chronicle",
        story_text=story_text,
        suggested_level=None,
        difficulty=None,
        quest_points_rating=None,
        mobiles_rating=None,
        puzzle_rating=None,
        puzzle_note=None,
        overall_rating=None,
        equipment_rating=None,
        equipment_note=None,
        raw_text=body_plain.strip(),
        puzzle_type=p_type,
        puzzle_solvable=p_solv,
    )


def parse_label_block_quest_entry(keyword: str, body_plain: str) -> Optional[ParsedCatalogQuest]:
    lines = [strip_ansi(l).rstrip("\r") for l in body_plain.splitlines()]
    # Identify lines matching "Label : value" (avoid treating prose timestamps or URLs as labels)
    label_rows: list[tuple[int, str, str]] = []
    for idx, line in enumerate(lines):
        if PURE_BORDER_LINE_RE.match(line):
            continue
        m = LABEL_LINE_RE.match(line)
        if m:
            lbl = m.group(1).strip()
            lbl_low = lbl.lower()
            if lbl_low in NON_QUEST_HELP_LABELS:
                continue
            # Require either a recognized quest label or `Label : short/rating value`
            if lbl_low in CORE_LABEL_ALIASES or lbl_low in RATING_LABELS or len(lbl.split()) <= 3:
                label_rows.append((idx, lbl, m.group(2).strip()))

    if not label_rows:
        return None

    # Require strong quest/area-guide signal: at least 2 core quest labels
    # (or 1 core quest label + at least 1 other label line)
    core_hits = sum(1 for _, lbl, _ in label_rows if lbl.lower() in CORE_LABEL_ALIASES)
    if core_hits == 0:
        return None
    if core_hits == 1 and len(label_rows) < 2:
        return None

    first_label_idx = label_rows[0][0]
    pre_lines = [
        _strip_box_borders(l)
        for l in lines[:first_label_idx]
        if l.strip() and not PURE_BORDER_LINE_RE.match(l)
    ]
    pre_lines = [l for l in pre_lines if l]

    title: Optional[str] = None
    story_lines = list(pre_lines)
    if pre_lines:
        first_cand = pre_lines[0].strip()
        is_header_like = (
            len(first_cand) <= 64
            and not first_cand.endswith((".", "!", "?"))
            and ":" not in first_cand
        )
        if is_header_like:
            title = smart_title(first_cand)
            story_lines = pre_lines[1:]
    if not title:
        title = smart_title(keyword)

    story_text = re.sub(r"\s+", " ", " ".join(story_lines)).strip()

    # Parse label entries with continuation lines inside the label block
    parsed_labels: list[tuple[str, str]] = []
    label_line_indices = {idx for idx, _, _ in label_rows}
    current_label: Optional[str] = None
    current_parts: list[str] = []

    def flush_label() -> None:
        nonlocal current_label, current_parts
        if current_label is not None:
            parsed_labels.append((current_label, " ".join(current_parts).strip()))
        current_label = None
        current_parts = []

    for idx in range(first_label_idx, len(lines)):
        raw_l = lines[idx]
        stripped = _strip_box_borders(raw_l)
        if not stripped or PURE_BORDER_LINE_RE.match(raw_l):
            continue
        if idx in label_line_indices:
            m = LABEL_LINE_RE.match(raw_l)
            if m:
                flush_label()
                current_label = m.group(1).strip()
                current_parts = [m.group(2).strip()]
                continue
        if current_label is not None:
            # Stop appending if a new non-quest footer section starts (e.g. "See also:")
            m_other = LABEL_LINE_RE.match(raw_l)
            if m_other and m_other.group(1).strip().lower() in NON_QUEST_HELP_LABELS:
                flush_label()
                break
            current_parts.append(stripped)

    flush_label()

    suggested_level: Optional[int] = None
    difficulty: Optional[str] = None
    quest_points_rating: Optional[str] = None
    mobiles_rating: Optional[str] = None
    puzzle_rating: Optional[str] = None
    puzzle_note: Optional[str] = None
    overall_rating: Optional[str] = None
    equipment_rating: Optional[str] = None
    equipment_note: Optional[str] = None
    extra_labels: dict[str, str] = {}
    ratings_seen: list[tuple[str, str]] = []

    for lbl, full_val in parsed_labels:
        lbl_low = lbl.lower()
        canonical = CORE_LABEL_ALIASES.get(lbl_low)
        rating_word, note = _split_rating_and_note(full_val)

        if canonical == "suggested_level":
            m_int = FIRST_INT_RE.search(full_val)
            if m_int:
                suggested_level = int(m_int.group(1))
            extra_labels[lbl] = full_val
        elif canonical == "difficulty":
            difficulty = rating_word or full_val
            if difficulty:
                ratings_seen.append((lbl, difficulty))
        elif canonical == "quest_points_rating":
            quest_points_rating = rating_word or full_val
            if quest_points_rating:
                ratings_seen.append((lbl, quest_points_rating))
        elif canonical == "mobiles_rating":
            mobiles_rating = rating_word or full_val
            if mobiles_rating:
                ratings_seen.append((lbl, mobiles_rating))
        elif canonical == "puzzle_rating":
            puzzle_rating = rating_word or full_val
            puzzle_note = note
            if puzzle_rating:
                ratings_seen.append((lbl, puzzle_rating))
        elif canonical == "overall_rating":
            overall_rating = rating_word or full_val
            if overall_rating:
                ratings_seen.append((lbl, overall_rating))
        elif canonical == "equipment_rating":
            equipment_rating = rating_word or full_val
            equipment_note = note
            if equipment_rating:
                ratings_seen.append((lbl, equipment_rating))
        else:
            extra_labels[lbl] = full_val
            if lbl_low in RATING_LABELS and rating_word:
                ratings_seen.append((lbl, rating_word))
            elif rating_word and rating_word.lower() in KNOWN_RATING_RANKS:
                ratings_seen.append((lbl, rating_word))

    p_type, p_solv = classify_puzzle(puzzle_rating, puzzle_note, story_text)
    return ParsedCatalogQuest(
        title=title,
        keyword=keyword,
        entry_type="quest_guide",
        story_text=story_text,
        suggested_level=suggested_level,
        difficulty=difficulty,
        quest_points_rating=quest_points_rating,
        mobiles_rating=mobiles_rating,
        puzzle_rating=puzzle_rating,
        puzzle_note=puzzle_note,
        overall_rating=overall_rating,
        equipment_rating=equipment_rating,
        equipment_note=equipment_note,
        raw_text=body_plain.strip(),
        extra_labels=extra_labels,
        ratings_seen=ratings_seen,
        puzzle_type=p_type,
        puzzle_solvable=p_solv,
    )


def parse_help_quest_or_chronicle(keyword: str, body_plain: str) -> Optional[ParsedCatalogQuest]:
    chronicle = parse_chronicle_entry(keyword, body_plain)
    if chronicle is not None:
        return chronicle
    return parse_label_block_quest_entry(keyword, body_plain)


def _match_entity_in_story(entity_name: str, story_lower: str) -> bool:
    name = entity_name.strip().lower()
    if len(name) < 3:
        return False
    candidates = [name]
    for article in ("the ", "a ", "an "):
        if name.startswith(article) and len(name[len(article):]) >= 3:
            candidates.append(name[len(article):].strip())
    # Also match core proper-noun tail after "of " when distinct (e.g. "Plains of Myrlith" -> "Myrlith")
    if " of " in name:
        tail = name.split(" of ", 1)[1].strip()
        if len(tail) >= 4:
            candidates.append(tail)

    for cand in candidates:
        if re.search(rf"(?<![a-z0-9]){re.escape(cand)}(?![a-z0-9])", story_lower):
            return True
    return False


def extract_riddle_noun_candidates(
    riddle_text: str,
    *,
    exclude: Optional[set[str]] = None,
    limit: int = MAX_RIDDLE_ATTEMPTS,
) -> list[str]:
    """Build distinct candidate answers from nouns in riddle text (Python stdlib only)."""
    plain = strip_ansi(riddle_text)
    excluded = {e.strip().lower() for e in (exclude or set())}

    # Strip meta-prefix up to first colon if framing like "Sphinx asks:" unless content is short
    scored: dict[str, int] = {}
    order: list[str] = []

    tokens_with_spans = list(re.finditer(r"[A-Za-z][A-Za-z'-]*", plain))
    for idx, m in enumerate(tokens_with_spans):
        raw_w = m.group(0).strip("'-")
        low = raw_w.lower()
        if len(low) < 2 or low in STOPWORDS_FOR_NOUNS:
            continue

        # Skip gerunds/participles or obvious adverbs
        if low.endswith(("ing", "ly")) and len(low) > 5:
            continue

        # Singularize simple plural if useful, keeping natural noun form too
        cand = low
        prev_word = tokens_with_spans[idx - 1].group(0).lower() if idx > 0 else ""

        score = 1
        # Strong noun syntactic cues: preceded by determiner or quantifier
        if prev_word in ("a", "an", "the", "my", "your", "his", "her", "its", "no", "every", "this", "that"):
            score += 4
        elif prev_word in ("of", "with", "without", "within", "on", "in", "by", "from"):
            score += 2
        if raw_w[0].isupper() and idx > 0:
            score += 2

        if cand not in excluded:
            if cand not in scored:
                order.append(cand)
                scored[cand] = score
            else:
                scored[cand] += score

        # Also offer singular root if plural (e.g., "cities"->"city", "trees"->"tree") without exceeding limit
        singular: Optional[str] = None
        if low.endswith("ies") and len(low) > 4:
            singular = low[:-3] + "y"
        elif low.endswith("es") and len(low) > 4 and low[-3] in ("s", "x", "z", "h"):
            singular = low[:-2]
        elif low.endswith("s") and not low.endswith("ss") and len(low) > 3:
            singular = low[:-1]
        if singular and singular not in STOPWORDS_FOR_NOUNS and singular not in excluded:
            if singular not in scored:
                order.append(singular)
                scored[singular] = max(1, score - 1)

    ranked = sorted(order, key=lambda w: (-scored[w], order.index(w)))
    return ranked[:limit]


def normalize_riddle_text(text: str) -> str:
    clean = strip_ansi(text).strip().lower()
    return re.sub(r"\s+", " ", clean)


LORE_EXPLICIT_ANSWER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:answer(?:\s+to\s+[^.:'\"]{1,40})?\s+is|key\s*word\s+is|passphrase\s+is|"
        r"speak\s+the\s+word|utter\s+the\s+word|only\s+the\s+word|responds?\s+to)\s*"
        r"[:\-]?\s*['\"]([A-Za-z][A-Za-z' -]{1,35})['\"]",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:plaque|inscription|tablet|tome|book|chronicle|scroll|etching|engraving)\s+"
        r"(?:reads?|states?|declares?|whispers?|carved)\s*[:,\-]?\s*['\"]([A-Za-z][A-Za-z' -]{1,35})['\"]",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:answer\s+is|secrets?\s+lie\s+in|true\s+name\s+is)\s+([A-Za-z]{3,24})\b",
        re.IGNORECASE,
    ),
)


def extract_lore_clue_candidates(
    db: BotDatabase,
    riddle_text: str,
    *,
    area: Optional[str] = None,
    room_key: Optional[str] = None,
    exclude: Optional[set[str]] = None,
    limit: int = MAX_RIDDLE_ATTEMPTS,
) -> list[str]:
    """Extract high-signal answer candidates from same-area room descriptions, plaques/books, and help_topics."""
    if not hasattr(db, "get_area_lore_texts"):
        return []
    plain_riddle = strip_ansi(riddle_text)
    excluded = {e.strip().lower() for e in (exclude or set())}
    riddle_tokens = [
        w.lower()
        for w in re.findall(r"[A-Za-z][A-Za-z'-]{2,}", plain_riddle)
        if w.lower() not in STOPWORDS_FOR_NOUNS
    ]
    riddle_token_set = set(riddle_tokens)
    riddle_bigrams = {
        f"{riddle_tokens[i]} {riddle_tokens[i + 1]}"
        for i in range(len(riddle_tokens) - 1)
    }

    lore_docs = db.get_area_lore_texts(area=area, room_key=room_key, keywords=riddle_tokens[:8])
    if not lore_docs:
        return []

    scored: dict[str, int] = {}
    order: list[str] = []

    def add_cand(raw_cand: str, score: int) -> None:
        clean_c = re.sub(r"\s+", " ", strip_ansi(raw_cand).strip(" '\".,!?;:-")).lower()
        if not clean_c or len(clean_c) < 2 or len(clean_c) > 40:
            return
        if clean_c in excluded or clean_c in STOPWORDS_FOR_NOUNS:
            return
        if len(clean_c.split()) > 4:
            return
        if clean_c not in scored:
            order.append(clean_c)
            scored[clean_c] = score
        else:
            scored[clean_c] = max(scored[clean_c], score)

    for doc in lore_docs:
        doc_text = strip_ansi(str(doc.get("text") or ""))
        if not doc_text:
            continue
        # Source weight: local room plaque/book/secret > same-area room > help_topic
        src_type = str(doc.get("source_type") or "")
        src_bonus = 6 if "secret_discovery" in src_type else (4 if "room" in src_type else 3)

        sentences = re.split(r"(?<=[.!?])\s+|\n+", doc_text)
        for sent in sentences:
            s_clean = sent.strip()
            if not s_clean:
                continue
            s_low = s_clean.lower()
            s_tokens = [
                w.lower()
                for w in re.findall(r"[A-Za-z][A-Za-z'-]{2,}", s_clean)
                if w.lower() not in STOPWORDS_FOR_NOUNS
            ]
            s_token_set = set(s_tokens)
            overlap = len(riddle_token_set & s_token_set)
            bigram_overlap = sum(1 for bg in riddle_bigrams if bg in s_low)

            # 1. Explicit answer / quoted inscription cues inside overlapping or riddle-referencing sentences
            mentions_riddle_meta = any(
                m in s_low for m in ("riddle", "sphinx", "answer", "plaque", "book", "tome", "inscription", "gate", "shrine", "word")
            )
            if overlap >= 1 or bigram_overlap >= 1 or mentions_riddle_meta:
                for pat in LORE_EXPLICIT_ANSWER_PATTERNS:
                    for m in pat.finditer(s_clean):
                        ans_phrase = m.group(1).strip()
                        add_cand(ans_phrase, 25 + src_bonus + overlap * 4 + bigram_overlap * 6)
                for qm in re.finditer(r"['\"]([A-Za-z][A-Za-z' -]{1,35})['\"]", s_clean):
                    q_val = qm.group(1).strip()
                    if overlap >= 1 or mentions_riddle_meta:
                        add_cand(q_val, 18 + src_bonus + overlap * 3 + bigram_overlap * 5)

            # 2. Phrase/sentence overlap clue: words emphasized in lore sentence that are NOT verbatim stop/meta words
            if overlap >= 2 or bigram_overlap >= 1:
                # Extract non-overlapping distinctive nouns from this matching lore sentence
                novel_tokens = [t for t in s_tokens if t not in riddle_token_set and t not in STOPWORDS_FOR_NOUNS]
                for idx_t, tok in enumerate(novel_tokens):
                    if tok.endswith(("ing", "ly")) and len(tok) > 5:
                        continue
                    bonus = 10 + src_bonus + overlap * 2 + bigram_overlap * 4
                    if idx_t == len(novel_tokens) - 1:
                        bonus += 2
                    add_cand(tok, bonus)

    ranked = sorted(order, key=lambda w: (-scored[w], order.index(w)))
    return ranked[:limit]


class QuestCatalogManager:
    """Scans help files into quest_catalog & rating_scale, links entities, chooses quests, and writes reports."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        report_path: str | Path = "docs/quest_report.txt",
    ) -> None:
        self.db = db
        self.report_path = Path(report_path)

    def ingest_help_entry(self, keyword: str, body_plain: str) -> Optional[ParsedCatalogQuest]:
        parsed = parse_help_quest_or_chronicle(keyword, body_plain)
        if parsed is None:
            return None

        # Record rating words raw in quest_catalog and build rating_scale with numeric rank
        for category_lbl, raw_word in parsed.ratings_seen:
            rank, is_known = infer_rating_rank(raw_word)
            self.db.upsert_rating_scale(
                rating_word=raw_word,
                numeric_rank=rank,
                category=category_lbl,
                is_known_order=is_known,
            )

        linked_areas, linked_rooms, linked_mobs, needs_review, review_reason = (
            self._compute_entity_links(parsed.story_text, parsed.title)
        )

        self.db.upsert_quest_catalog_entry(
            title=parsed.title,
            keyword=parsed.keyword,
            story_text=parsed.story_text,
            suggested_level=parsed.suggested_level,
            difficulty=parsed.difficulty,
            quest_points_rating=parsed.quest_points_rating,
            mobiles_rating=parsed.mobiles_rating,
            puzzle_rating=parsed.puzzle_rating,
            puzzle_note=parsed.puzzle_note,
            overall_rating=parsed.overall_rating,
            equipment_rating=parsed.equipment_rating,
            equipment_note=parsed.equipment_note,
            raw_text=parsed.raw_text,
            entry_type=parsed.entry_type,
            extra_labels=parsed.extra_labels,
            puzzle_type=parsed.puzzle_type,
            puzzle_solvable=parsed.puzzle_solvable,
            linked_areas=linked_areas,
            linked_rooms=linked_rooms,
            linked_mobs=linked_mobs,
            needs_review=needs_review,
            review_reason=review_reason,
        )
        return parsed

    def _compute_entity_links(
        self, story_text: str, title: str = ""
    ) -> tuple[list[str], list[dict[str, Any]], list[str], bool, Optional[str]]:
        haystack = f"{story_text}\n{title}".strip().lower()
        story_only_lower = (story_text or "").strip().lower()
        # Prompt specifies matching names in story_text against areas, rooms, mobs
        match_target = story_only_lower if story_only_lower else haystack

        linked_areas: list[str] = []
        area_rows = self.db.conn.execute("SELECT name FROM areas ORDER BY name ASC").fetchall()
        for r in area_rows:
            aname = str(r["name"])
            if _match_entity_in_story(aname, match_target) and aname not in linked_areas:
                linked_areas.append(aname)

        linked_rooms: list[dict[str, Any]] = []
        seen_room_keys: set[str] = set()
        room_rows = self.db.conn.execute(
            "SELECT room_key, vnum, title, area FROM rooms ORDER BY vnum ASC"
        ).fetchall()
        for r in room_rows:
            rtitle = str(r["title"])
            if _match_entity_in_story(rtitle, match_target) and r["room_key"] not in seen_room_keys:
                seen_room_keys.add(r["room_key"])
                linked_rooms.append(
                    {
                        "room_key": r["room_key"],
                        "vnum": int(r["vnum"]),
                        "title": rtitle,
                        "area": r["area"],
                    }
                )

        linked_mobs: list[str] = []
        mob_rows = self.db.conn.execute("SELECT name FROM mobs ORDER BY name ASC").fetchall()
        for r in mob_rows:
            mname = str(r["name"])
            if _match_entity_in_story(mname, match_target) and mname not in linked_mobs:
                linked_mobs.append(mname)

        unlinked = (not linked_areas) and (not linked_rooms) and (not linked_mobs)
        review_reason = "unlinked_no_area_room_mob_match" if unlinked else None
        return linked_areas, linked_rooms, linked_mobs, unlinked, review_reason

    def scan_help_topics(self) -> dict[str, int]:
        """Scan all stored help_topics bodies for quest & area-guide/chronicle entries."""
        topics = self.db.get_all_help_topics_with_body()
        ingested = 0
        chronicles = 0
        guides = 0
        for row in topics:
            body = row.get("body_plain") or ""
            kw = row["primary_keyword"]
            parsed = self.ingest_help_entry(kw, body)
            if parsed is not None:
                ingested += 1
                if parsed.entry_type == "chronicle":
                    chronicles += 1
                else:
                    guides += 1
        unlinked_count = self.link_all_catalog_quests()
        return {
            "scanned": len(topics),
            "ingested": ingested,
            "guides": guides,
            "chronicles": chronicles,
            "needs_review": unlinked_count,
        }

    def link_all_catalog_quests(self) -> int:
        rows = self.db.get_quest_catalog()
        needs_review_count = 0
        for q in rows:
            linked_areas, linked_rooms, linked_mobs, needs_review, reason = (
                self._compute_entity_links(q.get("story_text") or "", q.get("title") or "")
            )
            self.db.update_quest_catalog_links(
                q["keyword"],
                linked_areas=linked_areas,
                linked_rooms=linked_rooms,
                linked_mobs=linked_mobs,
                needs_review=needs_review,
                review_reason=reason,
            )
            if needs_review:
                needs_review_count += 1
        return needs_review_count

    def _rating_rank(self, word: Optional[str]) -> Optional[int]:
        if not word:
            return None
        db_rank = self.db.get_rating_rank(word)
        if db_rank is not None:
            return db_rank
        r, _ = infer_rating_rank(word)
        return r

    def _gear_upgrades_wanted(self, override: Optional[bool]) -> bool:
        if override is not None:
            return bool(override)
        wants = [w for w in self.db.get_gear_want_list() if not int(w.get("acquired") or 0)]
        if wants:
            return True
        equipped = self.db.get_equipped_gear()
        return len(equipped) < 8

    def _bot_difficulty_caps(
        self,
        player_level: int,
        *,
        max_mobile_rank: Optional[int],
        max_puzzle_rank: Optional[int],
    ) -> tuple[int, int]:
        if max_mobile_rank is not None:
            m_cap = int(max_mobile_rank)
        elif player_level < 10:
            m_cap = 3  # Medium
        elif player_level < 25:
            m_cap = 5  # Hard
        else:
            m_cap = 6  # Very Hard

        if max_puzzle_rank is not None:
            p_cap = int(max_puzzle_rank)
        elif player_level < 10:
            p_cap = 4
        else:
            p_cap = 5
        return m_cap, p_cap

    def score_catalog_quest(
        self,
        entry: dict[str, Any],
        player_state: dict[str, Any],
        *,
        max_mobile_rank: Optional[int] = None,
        max_puzzle_rank: Optional[int] = None,
        gear_upgrades_wanted: Optional[bool] = None,
    ) -> tuple[bool, float, str]:
        """Evaluate eligibility and score for a catalog quest at character level L."""
        # 1. Avoid quests whose puzzle type the solver cannot yet handle
        if not int(entry.get("puzzle_solvable", 1)):
            return False, -9999.0, f"unsupported_puzzle_type:{entry.get('puzzle_type')}"

        # Skip already completed or needs_review/blocked/abandoned quests matching title/keyword
        done_q = self.db.get_quest(entry["title"]) or self.db.get_quest(entry["keyword"])
        if done_q and (
            str(done_q.get("status") or "").lower()
            in ("completed", "blocked", "abandoned", "needs_review")
            or int(done_q.get("needs_review") or 0) == 1
        ):
            return False, -9999.0, "already_completed_or_needs_review"

        lvl = int(player_state.get("level") or 1)
        m_cap, p_cap = self._bot_difficulty_caps(
            lvl, max_mobile_rank=max_mobile_rank, max_puzzle_rank=max_puzzle_rank
        )
        upgrades_wanted = self._gear_upgrades_wanted(gear_upgrades_wanted)

        # Match Mobiles and Puzzle difficulty to what the bot can do
        mob_rank = self._rating_rank(entry.get("mobiles_rating"))
        puz_rank = self._rating_rank(entry.get("puzzle_rating"))
        if mob_rank is not None and mob_rank > m_cap:
            return False, -5000.0, f"mobiles_too_hard:{mob_rank}>{m_cap}"
        if puz_rank is not None and puz_rank > p_cap:
            return False, -5000.0, f"puzzle_too_hard:{puz_rank}>{p_cap}"

        # Level fit: prefer suggested_level at or below L (not far below)
        sugg = entry.get("suggested_level")
        if sugg is not None:
            s_lvl = int(sugg)
            if s_lvl > lvl + 2:
                return False, -4000.0, f"level_too_high:{s_lvl}>{lvl}"
            delta = lvl - s_lvl  # >= -2
            if delta < 0:
                # Slightly above character level
                level_score = 12.0 - abs(delta) * 10.0
            elif delta <= 8:
                # Sweet spot: at or shortly below character level
                level_score = 45.0 - (delta * 1.5)
            else:
                # Far below character level -> penalize heavily
                level_score = max(-40.0, 20.0 - (delta * 3.0))
        else:
            # Chronicles / guides without suggested level can still run if no better level-matched guide exists
            level_score = 0.0

        # Weight Quest Points highly
        qp_rank = self._rating_rank(entry.get("quest_points_rating")) or 0
        qp_score = qp_rank * 14.0

        # Equipment rating bonus when gear upgrades are wanted
        eq_rank = self._rating_rank(entry.get("equipment_rating")) or 0
        eq_score = eq_rank * (8.0 if upgrades_wanted else 1.5)

        # Capability match bonus
        cap_score = 0.0
        if mob_rank is not None:
            cap_score += max(0.0, 10.0 - abs(m_cap - mob_rank) * 2.0)
        if puz_rank is not None:
            cap_score += max(0.0, 8.0 - abs(p_cap - puz_rank) * 2.0)

        diff_rank = self._rating_rank(entry.get("difficulty"))
        if diff_rank is not None and diff_rank <= m_cap:
            cap_score += 2.0

        total = round(level_score + qp_score + eq_score + cap_score, 2)
        reason = (
            f"level_score={level_score:.1f}, qp={qp_score:.1f}, "
            f"eq={eq_score:.1f}, cap={cap_score:.1f}"
        )
        return True, total, reason

    def choose_catalog_quest(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        max_mobile_rank: Optional[int] = None,
        max_puzzle_rank: Optional[int] = None,
        gear_upgrades_wanted: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        st = player_state or self.db.get_character_state()
        candidates = self.db.get_quest_catalog()
        scored: list[tuple[float, dict[str, Any], str]] = []
        for entry in candidates:
            ok, sc, reason = self.score_catalog_quest(
                entry,
                st,
                max_mobile_rank=max_mobile_rank,
                max_puzzle_rank=max_puzzle_rank,
                gear_upgrades_wanted=gear_upgrades_wanted,
            )
            if ok:
                scored.append((sc, entry, reason))
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1]["title"]))
        best_score, best_entry, best_reason = scored[0]
        result = dict(best_entry)
        result["selection_score"] = best_score
        result["selection_reason"] = best_reason
        return result

    @staticmethod
    def extract_catalog_action_hints(entry: dict[str, Any]) -> dict[str, Any]:
        """Parse catalog links and story text into structured starting areas/rooms/mobs/interaction hints."""
        def _loads_list(raw: Any) -> list[Any]:
            if isinstance(raw, list):
                return raw
            try:
                val = json.loads(raw or "[]")
                return val if isinstance(val, list) else []
            except Exception:
                return []

        linked_areas = [str(a) for a in _loads_list(entry.get("linked_areas_json")) if a]
        linked_rooms = [r for r in _loads_list(entry.get("linked_rooms_json")) if isinstance(r, dict)]
        linked_mobs = [str(m) for m in _loads_list(entry.get("linked_mobs_json")) if m]
        story = str(entry.get("story_text") or "")
        puzzle_type = str(entry.get("puzzle_type") or "none")
        puzzle_note = str(entry.get("puzzle_note") or "")
        actions: list[str] = []
        if linked_areas or linked_rooms:
            actions.append("travel")
        if puzzle_type == "hidden_discovery" or any(
            w in f"{story} {puzzle_note}".lower() for w in ("secret", "hidden", "lever", "switch", "plaque", "book")
        ):
            actions.append("hidden_discovery")
        if puzzle_type == "riddle" or "riddle" in f"{story} {puzzle_note}".lower():
            actions.append("riddle")
        if linked_mobs:
            actions.append("slay")
        return {
            "linked_areas": linked_areas,
            "linked_rooms": linked_rooms,
            "linked_mobs": linked_mobs,
            "puzzle_type": puzzle_type,
            "actions": actions or ["explore"],
        }

    def build_quest_report_text(self) -> str:
        catalog = self.db.get_quest_catalog()
        unsolvable = [q for q in catalog if not int(q.get("puzzle_solvable", 1))]
        riddles_needing = [
            r
            for r in self.db.get_riddles()
            if (not r.get("answer")) or int(r.get("needs_review") or 0) == 1
        ]
        ts = datetime.now(timezone.utc).isoformat()

        lines = [
            "=== Dawn of Demise Bot — Quest Catalog Report ===",
            f"Generated: {ts}",
            f"Catalog size: {len(catalog)}",
            "",
            "=== Quests Grouped by Suggested Level ===",
        ]

        if not catalog:
            lines.append("(no catalog quests parsed yet)")
        else:
            grouped: dict[Optional[int], list[dict[str, Any]]] = {}
            for q in catalog:
                lvl = q.get("suggested_level")
                grouped.setdefault(int(lvl) if lvl is not None else None, []).append(q)

            numeric_levels = sorted(k for k in grouped if k is not None)
            for lvl in numeric_levels:
                lines.append(f"Suggested Level {lvl}:")
                for q in grouped[lvl]:
                    flags: list[str] = []
                    if int(q.get("needs_review") or 0):
                        flags.append("needs_review")
                    if not int(q.get("puzzle_solvable", 1)):
                        flags.append(f"unsolvable_puzzle:{q.get('puzzle_type')}")
                    flag_str = f" [{' | '.join(flags)}]" if flags else ""
                    lines.append(
                        f"  - {q['title']} (kw={q['keyword']}) | "
                        f"Diff={q.get('difficulty') or '-'} QP={q.get('quest_points_rating') or '-'} "
                        f"Mobs={q.get('mobiles_rating') or '-'} Puzzle={q.get('puzzle_rating') or '-'} "
                        f"Equip={q.get('equipment_rating') or '-'}{flag_str}"
                    )

            if None in grouped:
                lines.append("Unrated / Chronicles (No Suggested Level):")
                for q in grouped[None]:
                    flag_str = " [needs_review]" if int(q.get("needs_review") or 0) else ""
                    lines.append(
                        f"  - {q['title']} (kw={q['keyword']}, type={q.get('entry_type')}){flag_str}"
                    )

        lines.extend(["", "=== Puzzles Not Yet Solvable ==="])
        if not unsolvable:
            lines.append("None")
        else:
            for q in unsolvable:
                lines.append(
                    f"  - {q['title']} | type={q.get('puzzle_type')} | "
                    f"rating={q.get('puzzle_rating') or '-'} | note={q.get('puzzle_note') or '-'}"
                )

        lines.extend(["", "=== Riddles That Need Answers ==="])
        if not riddles_needing:
            lines.append("None")
        else:
            for r in riddles_needing:
                failed = json.loads(r.get("failed_answers_json") or "[]")
                lines.append(
                    f"  - [source={r.get('source') or 'unknown'} | needs_review={r.get('needs_review')} | "
                    f"failed={failed}] {r['text']}"
                )

        learned_patterns = self.db.get_quest_patterns(include_unverified=True)
        lines.extend(["", "=== Learned Quest Patterns ==="])
        if not learned_patterns:
            lines.append("None")
        else:
            for p in learned_patterns:
                lines.append(
                    f"  - [id={p['id']} | type={p['quest_type']} | status={p['status']} | "
                    f"solved={p['solved_count']} | source={p.get('source_help_keyword') or '-'}] "
                    f"{p['pattern_regex']}"
                )

        unmatched_samples = self.db.get_quest_samples(unmatched_only=True)
        lines.extend(["", "=== Unmatched Quest Samples ==="])
        if not unmatched_samples:
            lines.append("None")
        else:
            for s in unmatched_samples:
                lines.append(
                    f"  - [kind={s.get('sample_kind') or 'assignment'} | area={s.get('area') or '-'} | "
                    f"level={s.get('level') if s.get('level') is not None else '-'} | "
                    f"outcome={s.get('outcome') or '-'} | proposed_id={s.get('proposed_pattern_id') or '-'} | "
                    f"needs_review={s.get('needs_review')}] {s['text']}"
                )

        review_quests = self.db.get_quests_needing_review()
        lines.extend(["", "=== Quests Marked Needs Review ==="])
        if not review_quests:
            lines.append("None")
        else:
            for rq in review_quests:
                lines.append(
                    f"  - {rq['name']} (status={rq.get('status') or '-'}, "
                    f"type={rq.get('quest_type') or 'other'}, "
                    f"reason={rq.get('review_reason') or rq.get('last_error') or 'needs_review'})"
                )

        return "\n".join(lines) + "\n"

    def write_quest_report(self, report_path: Optional[str | Path] = None) -> Path:
        target = Path(report_path) if report_path is not None else self.report_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.build_quest_report_text(), encoding="utf-8")
        return target


class RiddleSolver:
    """Stores riddles in riddle_bank, replays known answers, and learns from <=3 noun guesses."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        pacing_delay_sec: float = 0.5,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.pacing_delay_sec = float(pacing_delay_sec)
        self._sleep = sleep_fn or asyncio.sleep

    @staticmethod
    def is_success_reply(lines: list[str]) -> bool:
        joined = "\n".join(strip_ansi(l).lower() for l in lines)
        return any(pat in joined for pat in RIDDLE_SUCCESS_PATTERNS)

    @staticmethod
    def is_failure_reply(lines: list[str]) -> bool:
        joined = "\n".join(strip_ansi(l).lower() for l in lines)
        return any(pat in joined for pat in RIDDLE_FAILURE_PATTERNS)

    def learn_answer(self, riddle_text: str, answer: str, *, source: Optional[str] = None) -> dict[str, Any]:
        norm = normalize_riddle_text(riddle_text)
        return self.db.upsert_riddle(
            text=riddle_text,
            normalized_text=norm,
            answer=answer.strip().lower(),
            source=source,
            success_count_delta=1,
            needs_review=False,
        )

    def load_riddles_from_records(self, records: list[dict[str, Any]]) -> dict[str, int]:
        """Seed or update riddle_bank entries cleanly from structured records."""
        loaded = 0
        with_answer = 0
        for rec in records:
            if not isinstance(rec, dict):
                continue
            raw_text = str(rec.get("text") or rec.get("question") or "").strip()
            if not raw_text:
                continue
            clean_text = strip_ansi(raw_text).strip()
            norm = normalize_riddle_text(clean_text)
            raw_ans = rec.get("answer")
            ans = str(raw_ans).strip().lower() if raw_ans is not None and str(raw_ans).strip() else None
            src = str(rec.get("source")).strip() if rec.get("source") else None
            self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                answer=ans,
                source=src,
                needs_review=False if ans else bool(rec.get("needs_review", True)),
            )
            loaded += 1
            if ans:
                with_answer += 1
        return {"loaded": loaded, "with_answer": with_answer}

    def import_riddles_from_file(self, file_path: str | Path) -> dict[str, int]:
        """Import riddles into riddle_bank from JSON (list/dict) or pipe/tab-delimited text."""
        p = Path(file_path)
        raw = p.read_text(encoding="utf-8")
        records: list[dict[str, Any]] = []
        if p.suffix.lower() == ".json":
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("riddles"), list):
                records = [r for r in data["riddles"] if isinstance(r, dict)]
            elif isinstance(data, dict):
                for q, a in data.items():
                    if isinstance(a, dict):
                        records.append({"text": q, **a})
                    else:
                        records.append({"text": q, "answer": a, "source": p.name})
            elif isinstance(data, list):
                records = [r for r in data if isinstance(r, dict)]
        else:
            for line in raw.splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                sep = "\t" if "\t" in s else "|"
                if sep in s:
                    parts = [part.strip() for part in s.split(sep)]
                    records.append(
                        {
                            "text": parts[0],
                            "answer": parts[1] if len(parts) > 1 and parts[1] else None,
                            "source": parts[2] if len(parts) > 2 and parts[2] else p.name,
                        }
                    )
                else:
                    records.append({"text": s, "answer": None, "source": p.name})
        return self.load_riddles_from_records(records)

    async def solve_riddle(
        self,
        riddle_text: str,
        *,
        source: Optional[str] = None,
        command_template: str = "say {answer}",
        area: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_text = strip_ansi(riddle_text).strip()
        norm = normalize_riddle_text(clean_text)

        row = self.db.get_riddle(clean_text, norm)
        if row is None:
            row = self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                source=source,
                needs_review=False,
            )

        failed_list: list[str] = json.loads(row.get("failed_answers_json") or "[]")
        failed_lower = {x.strip().lower() for x in failed_list}

        # 1. Replay known answer if stored and not in failed_answers
        known_answer = row.get("answer")
        if known_answer and known_answer.strip().lower() not in failed_lower:
            cmd = command_template.format(answer=known_answer.strip())
            try:
                res = await self.gate.send(cmd, cooldown_key=f"riddle:{norm[:40]}:{known_answer.lower()}")
            except FailedActionError as exc:
                return {"solved": False, "answer": None, "reason": str(exc), "attempts": []}

            if res.outcome == "ok" and (self.is_success_reply(res.lines) or not self.is_failure_reply(res.lines)):
                updated = self.db.upsert_riddle(
                    text=clean_text,
                    normalized_text=norm,
                    answer=known_answer.strip(),
                    source=source,
                    success_count_delta=1,
                    needs_review=False,
                )
                return {
                    "solved": True,
                    "replayed": True,
                    "answer": known_answer.strip(),
                    "success_count": updated.get("success_count", 1),
                    "attempts": [known_answer.strip()],
                    "lines": res.lines,
                }
            # Stored answer was rejected by game; add to failed list and fall through
            failed_lower.add(known_answer.strip().lower())
            self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                failed_answers=[known_answer.strip()],
            )

        # 2. Unknown riddle: never repeat failed answers; cap total failed guesses at MAX_RIDDLE_ATTEMPTS (3)
        remaining_budget = max(0, MAX_RIDDLE_ATTEMPTS - len(failed_lower))
        if remaining_budget == 0:
            self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                source=source,
                needs_review=True,
            )
            return {
                "solved": False,
                "replayed": False,
                "answer": None,
                "needs_review": True,
                "reason": "max_riddle_attempts_exhausted",
                "attempts": [],
            }

        # Prefer phrase-level lore clues from same-area room descriptions/books/plaques & help_topics first
        lore_candidates = extract_lore_clue_candidates(
            self.db,
            clean_text,
            area=area,
            room_key=room_key,
            exclude=failed_lower,
            limit=remaining_budget,
        )
        noun_candidates = extract_riddle_noun_candidates(
            clean_text,
            exclude=failed_lower | {c.lower() for c in lore_candidates},
            limit=remaining_budget,
        )
        candidates = (lore_candidates + noun_candidates)[:remaining_budget]
        if not candidates:
            self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                source=source,
                needs_review=True,
            )
            return {
                "solved": False,
                "replayed": False,
                "answer": None,
                "needs_review": True,
                "reason": "no_untried_noun_candidates",
                "attempts": [],
            }

        attempts: list[str] = []
        for idx, cand in enumerate(candidates):
            if idx > 0 and self.pacing_delay_sec > 0:
                await self._sleep(self.pacing_delay_sec)

            cmd = command_template.format(answer=cand)
            attempts.append(cand)
            try:
                res = await self.gate.send(cmd, cooldown_key=f"riddle:{norm[:40]}:{cand}")
            except FailedActionError as exc:
                failed_lower.add(cand.lower())
                self.db.upsert_riddle(
                    text=clean_text,
                    normalized_text=norm,
                    source=source,
                    failed_answers=[cand],
                    needs_review=True,
                )
                return {
                    "solved": False,
                    "replayed": False,
                    "answer": None,
                    "needs_review": True,
                    "reason": str(exc),
                    "attempts": attempts,
                }

            if res.outcome == "ok" and self.is_success_reply(res.lines):
                updated = self.learn_answer(clean_text, cand, source=source)
                return {
                    "solved": True,
                    "replayed": False,
                    "learned": True,
                    "answer": cand,
                    "lore_matched": cand in lore_candidates,
                    "success_count": updated.get("success_count", 1),
                    "attempts": attempts,
                    "lines": res.lines,
                }

            failed_lower.add(cand.lower())
            self.db.upsert_riddle(
                text=clean_text,
                normalized_text=norm,
                source=source,
                failed_answers=[cand],
            )

        # Stayed unsolved after trying candidates -> mark needs_review with full riddle text
        self.db.upsert_riddle(
            text=clean_text,
            normalized_text=norm,
            source=source,
            needs_review=True,
        )
        return {
            "solved": False,
            "replayed": False,
            "answer": None,
            "needs_review": True,
            "reason": "riddle_unsolved_needs_review",
            "attempts": attempts,
        }


def import_riddles_file_to_db(db: BotDatabase, file_path: str | Path) -> dict[str, int]:
    """Offline helper to load/import riddles into SQLite riddle_bank without touching MUD transport."""
    gate = CommandGate(db, lambda _cmd: asyncio.sleep(0, result=[]))
    solver = RiddleSolver(db, gate, pacing_delay_sec=0.0)
    return solver.import_riddles_from_file(file_path)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m dod_bot_pkg.quest_catalog",
        description="Manage Dawn of Demise quest_catalog reports and riddle_bank imports locally.",
    )
    parser.add_argument("--db", default="dod_master.db", help="Path to SQLite database (default: dod_master.db)")
    parser.add_argument("--import-riddles", dest="import_riddles", help="JSON or pipe/tsv file to import into riddle_bank")
    parser.add_argument("--list-review", action="store_true", help="Print riddles needing review")
    parser.add_argument("--report", help="Write quest_report.txt to specified path")
    args = parser.parse_args(argv)

    db = BotDatabase(args.db)
    try:
        if args.import_riddles:
            summary = import_riddles_file_to_db(db, args.import_riddles)
            print(json.dumps({"imported": summary}))
        if args.report:
            mgr = QuestCatalogManager(db, report_path=args.report)
            out_path = mgr.write_quest_report(args.report)
            print(json.dumps({"report": str(out_path)}))
        if args.list_review:
            rows = db.get_riddles(needs_review=True)
            print(json.dumps([{"id": r["id"], "source": r.get("source"), "text": r["text"]} for r in rows]))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
