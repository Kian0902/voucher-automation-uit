"""
The three report CSVs loaded into memory once, and the five lookups built on them.

Replaces the PostgreSQL database and the lookup API. The result dicts are the ones the API
returned, key for key, so the prompts, the agents and the UI see no difference. The files are
read on the first lookup or on an explicit load_tables() call at app start, and not again until
the process restarts.
"""

import csv
import io
import re
import time
from bisect import bisect_left
from pathlib import Path

from normalize import compact_key, normalize_name, normalize_words


REPORTS_DIR = Path(__file__).resolve().parent.parent / "data" / "koststed_tables"
REPORT_A = REPORTS_DIR / "Ansattreferanse_med_koststed.csv"
REPORT_B = REPORTS_DIR / "Innkjøpsordrenummer_med_koststed.csv"
REPORT_C = REPORTS_DIR / "Koststed_med_beskrivelse.csv"

# The column layout is assumed by the loaders, so a new export is checked against it first.
HEADER_A = ["Navn", "Koststedsnr.", "Koststedsnavn"]
HEADER_B = ["Innkjøpsordrenr (IO hode)", "Koststedsnr. (IO hode)", "Koststedsnavn (IO hode)"]
HEADER_C = ["Koststedsnr.", "Koststedsnavn"]

# More candidates than this is not a suggestion, the caseworker gets "too_many" instead.
MAX_CANDIDATES = 10
# shorter query words are never matched with a letter of tolerance: too many neighbours
FUZZY_MIN_WORD_LENGTH = 4
# a catalog shortcut shorter than this is never matched as the start of a reference
SHORTCUT_MIN_LENGTH = 3
# the approximate search runs once per level, strictest first, and stops at the first that answers:
# a query word is read as the start of a longer name word only from this many letters
PREFIX_LIMITS = (5, 4, 3, 2)
# one unknown word of this many letters can be a name written without spaces, cut into known name
# words of GLUED_MIN_PART letters or more
GLUED_MIN_LENGTH = 6
GLUED_MIN_PART = 3

IO_PATTERN = re.compile(r"6\d{8}")
KOSTSTED_PATTERN = re.compile(r"\d{8}")


# TABLES

class LookupTables:
    """
    The loaded reports and the indexes the lookups read.

    persons holds one dict per usable row of report A in file order, with the response fields
    name, koststed and koststed_name plus the normalized key and the set of its words. After them
    come the koststed names of report C, so that a reference such as a project name is looked up
    the same way; "kind" tells "person" and "koststed" apart. persons_by_key and persons_by_word
    map to positions in that list, so every search returns hits in file order, as the database did.
    """

    def __init__(self):
        self.persons = []
        self.persons_by_key = {}
        self.persons_by_word = {}
        self.sorted_words = []
        # compact key (letters and digits only) -> positions, so "A-27" and "A27" meet
        self.persons_by_compact = {}
        # positions of the report C names, the entries a shortcut search reads
        self.koststed_name_positions = []
        self.ios = {}
        self.ios_by_koststed = {}
        self.koststeder = {}
        self.skipped_names = 0
        self.unknown_ios = 0
        self.skipped_koststeder = []


_TABLES = None


# LOADING

def read_rows(csv_path: Path, expected_header: list) -> list:
    """
    Reads one report CSV and checks its header against the expected column layout.

    Args:
        csv_path (Path): Path to the report CSV.
        expected_header (list[str]): The column names the loader assumes.

    Returns:
        list[list[str]]: The data rows, without the header.

    Raises:
        ValueError: When the header differs or the file has no data rows.
    """

    with open(csv_path, encoding="utf-8-sig", newline="") as csv_file:
        text = csv_file.read()
    # Excel on a Norwegian PC writes "CSV UTF-8" with semicolons between the cells, but the
    # header line may come with commas (exports of 2026-11-11), so the whole file decides
    delimiter = ","
    if text.count(";") > text.count(","):
        delimiter = ";"
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    all_rows = list(reader)

    if len(all_rows) == 0:
        raise ValueError(f"{csv_path.name} is empty")

    # Excel also writes the empty columns to the right of the data, as trailing separators on
    # every line; those blank cells are not columns
    for row in all_rows:
        while len(row) > 0 and row[-1].strip() == "":
            row.pop()

    header = []
    for column_name in all_rows[0]:
        header.append(column_name.strip())
    # a header pasted as one comma-joined cell above semicolon rows (seen in an export of
    # 2026-11-11): split it on the other separator
    if len(header) == 1 and len(expected_header) > 1:
        other_delimiter = ","
        if delimiter == ",":
            other_delimiter = ";"
        header = []
        for column_name in all_rows[0][0].split(other_delimiter):
            header.append(column_name.strip())
    if header != expected_header:
        raise ValueError(f"{csv_path.name} has the columns {header}, expected {expected_header}")

    data_rows = all_rows[1:]
    if len(data_rows) == 0:
        raise ValueError(f"{csv_path.name} has a header but no rows")

    return data_rows


def _cell(row: list, index: int) -> str | None:
    """
    Gets one cell value from a row, stripped.

    Args:
        row (list[str]): A data row from read_rows().
        index (int): Column index.

    Returns:
        str | None: The value, or None when the cell is blank.
    """

    # a row ends early when its last columns were blank, since read_rows drops trailing blanks
    if index >= len(row):
        return None
    raw_value = row[index]
    stripped_value = raw_value.strip()
    if stripped_value == "":
        return None
    return stripped_value


def _is_koststed(value: str) -> bool:
    """
    Tells whether a value has the koststed format, exactly 8 digits.

    Args:
        value (str): The value to test.

    Returns:
        bool: True when the value is 8 digits.
    """

    return KOSTSTED_PATTERN.fullmatch(value) is not None


def load_persons(data_rows: list, tables: LookupTables, kind: str = "person") -> None:
    """
    Fills the persons list and its two indexes from rows shaped like report A.

    Rows without a usable name, empty or nothing left after normalizing, can never be looked up,
    so they are skipped and counted.

    Args:
        data_rows (list[list[str]]): Data rows of report A, or koststed names shaped like them.
        tables (LookupTables): The tables being built.
        kind (str): "person" for report A rows, "koststed" for the names of report C.
    """

    for row in data_rows:
        original_name = _cell(row, 0)
        koststed = _cell(row, 1)
        koststed_name = _cell(row, 2)

        if original_name is None:
            tables.skipped_names = tables.skipped_names + 1
            continue

        key = normalize_name(original_name)
        if key == "":
            tables.skipped_names = tables.skipped_names + 1
            continue

        words = set(key.split(" "))
        compact = compact_key(original_name)
        position = len(tables.persons)
        tables.persons.append({
            "name": original_name,
            "koststed": koststed,
            "koststed_name": koststed_name,
            "kind": kind,
            "key": key,
            "words": words,
            "compact": compact,
        })

        if key not in tables.persons_by_key:
            tables.persons_by_key[key] = []
        tables.persons_by_key[key].append(position)

        if compact not in tables.persons_by_compact:
            tables.persons_by_compact[compact] = []
        tables.persons_by_compact[compact].append(position)

        if kind == "koststed":
            tables.koststed_name_positions.append(position)

        for word in words:
            if word not in tables.persons_by_word:
                tables.persons_by_word[word] = set()
            tables.persons_by_word[word].add(position)


def load_ios(data_rows: list, tables: LookupTables) -> None:
    """
    Fills the ios dict and the per-koststed IO lists from report B.

    Rows where the koststed is not 8 digits (the "Ukjent" ones) keep their IO but get koststed
    None and the koststed_unknown flag instead. An IO that occurs twice keeps its first row.

    Args:
        data_rows (list[list[str]]): Data rows of report B.
        tables (LookupTables): The tables being built.
    """

    for row in data_rows:
        io = _cell(row, 0)
        koststed = _cell(row, 1)
        koststed_name = _cell(row, 2)

        if io is None:
            continue

        koststed_is_unknown = koststed is None or not _is_koststed(koststed)
        if koststed_is_unknown:
            tables.unknown_ios = tables.unknown_ios + 1
            koststed = None
            koststed_name = None

        if io in tables.ios:
            continue

        tables.ios[io] = {
            "koststed": koststed,
            "koststed_name": koststed_name,
            "koststed_unknown": koststed_is_unknown,
        }

        if koststed is not None:
            if koststed not in tables.ios_by_koststed:
                tables.ios_by_koststed[koststed] = []
            tables.ios_by_koststed[koststed].append(io)

    # the API listed the IOs of a koststed in ascending order
    for koststed in tables.ios_by_koststed:
        tables.ios_by_koststed[koststed].sort()


def load_koststeder(data_rows: list, tables: LookupTables) -> None:
    """
    Fills the koststed catalog from report C.

    Rows where the koststed is not 8 digits (the "Ukjent" row) are not real koststeder, so they
    are skipped and remembered.

    Args:
        data_rows (list[list[str]]): Data rows of report C.
        tables (LookupTables): The tables being built.
    """

    for row in data_rows:
        koststed = _cell(row, 0)
        description = _cell(row, 1)

        if koststed is None or not _is_koststed(koststed):
            tables.skipped_koststeder.append(koststed)
            continue

        tables.koststeder[koststed] = description


def load_koststed_names(tables: LookupTables) -> None:
    """
    Adds the koststed names of report C to the name index, after load_koststeder().

    The finance team keeps references of their own in the catalog, a project name or a shortcut
    such as "A-27", and those are looked up like persons.

    Args:
        tables (LookupTables): The tables being built, with koststeder filled.
    """

    name_rows = []
    for koststed, description in tables.koststeder.items():
        if description is not None:
            name_rows.append([description, koststed, description])
    load_persons(name_rows, tables, kind="koststed")


def load_tables(reports_dir: Path = REPORTS_DIR) -> LookupTables:
    """
    Reads the three reports from a folder and makes them the tables every lookup uses.

    Args:
        reports_dir (Path): The folder holding the three report CSVs.

    Returns:
        LookupTables: The loaded tables, also kept in the module for the lookups.

    Raises:
        FileNotFoundError: When a report file is missing.
        ValueError: When a header differs from the expected layout.
    """

    global _TABLES

    tables = LookupTables()
    rows_a = read_rows(reports_dir / REPORT_A.name, HEADER_A)
    rows_b = read_rows(reports_dir / REPORT_B.name, HEADER_B)
    rows_c = read_rows(reports_dir / REPORT_C.name, HEADER_C)
    load_persons(rows_a, tables)
    load_ios(rows_b, tables)
    load_koststeder(rows_c, tables)
    load_koststed_names(tables)
    tables.sorted_words = sorted(tables.persons_by_word)

    _TABLES = tables
    return tables


def get_tables() -> LookupTables:
    """
    Returns the loaded tables, loading them from the default folder on the first call.

    Returns:
        LookupTables: The tables every lookup reads.
    """

    if _TABLES is None:
        load_tables()
    return _TABLES


# LOOKUPS

def _person_dicts(tables: LookupTables, positions: list) -> list:
    """
    Turns person positions into response dicts.

    Args:
        tables (LookupTables): The loaded tables.
        positions (list[int]): Positions in tables.persons.

    Returns:
        list[dict]: One dict per person with name, koststed and koststed_name.
    """

    persons = []
    for position in positions:
        person = tables.persons[position]
        persons.append({
            "kind": person["kind"],
            "name": person["name"],
            "koststed": person["koststed"],
            "koststed_name": person["koststed_name"],
        })
    return persons


def _persons_with_all_words(tables: LookupTables, words: list) -> list:
    """
    Finds every person whose name contains all the given words, in file order.

    Args:
        tables (LookupTables): The loaded tables.
        words (list[str]): Normalized query words; duplicates do not matter.

    Returns:
        list[int]: Positions in tables.persons, ascending.
    """

    matching_positions = None
    for word in words:
        positions_with_word = tables.persons_by_word.get(word)
        if positions_with_word is None:
            return []
        if matching_positions is None:
            matching_positions = set(positions_with_word)
        else:
            matching_positions = matching_positions & positions_with_word

    if matching_positions is None:
        return []

    ordered_positions = sorted(matching_positions)
    return ordered_positions


def health() -> dict:
    """
    Reports that the tables are loaded and how many rows each holds.

    Returns:
        dict: status "ok" and the row counts per table.
    """

    tables = get_tables()
    person_count = 0
    for person in tables.persons:
        if person["kind"] == "person":
            person_count = person_count + 1
    counts = {
        "persons": person_count,
        "ios": len(tables.ios),
        "koststeder": len(tables.koststeder),
    }
    return {"status": "ok", "table_counts": counts}


def lookup_io(io: str) -> dict:
    """
    Looks up one IO (innkjøpsordrenummer) in report B.

    Args:
        io (str): The IO to look up, normally 9 digits starting with 6.

    Returns:
        dict: status is "found", "found_unknown_koststed" or "not_found".
    """

    tables = get_tables()
    stripped_io = io.strip()
    format_valid = IO_PATTERN.fullmatch(stripped_io) is not None

    entry = tables.ios.get(stripped_io)
    if entry is None:
        message_note = "IO is not in report B, so it is unknown to Unit4"
        return {"query": stripped_io, "format_valid": format_valid, "status": "not_found", "note": message_note}

    if entry["koststed_unknown"]:
        message_note = "the IO exists but report B lists its koststed as unknown"
        return {"query": stripped_io, "format_valid": format_valid, "status": "found_unknown_koststed", "note": message_note}

    return {"query": stripped_io, "format_valid": format_valid, "status": "found",
        "koststed": entry["koststed"], "koststed_name": entry["koststed_name"]}


def one_edit_apart(first: str, second: str) -> bool:
    """
    Tells whether two words differ by exactly one letter: inserted, dropped, replaced or swapped.

    Args:
        first (str): A normalized word.
        second (str): Another normalized word.

    Returns:
        bool: True for exactly one edit, False for equal words and for two or more edits.

    Example:
        one_edit_apart("morsund", "moursund") -> True
    """

    if first == second:
        return False
    if abs(len(first) - len(second)) > 1:
        return False

    index_first = 0
    index_second = 0
    edits = 0
    while index_first < len(first) and index_second < len(second):
        if first[index_first] == second[index_second]:
            index_first = index_first + 1
            index_second = index_second + 1
            continue
        edits = edits + 1
        if edits > 1:
            return False
        if len(first) == len(second):
            swapped = (
                index_first + 1 < len(first)
                and first[index_first] == second[index_second + 1]
                and first[index_first + 1] == second[index_second]
            )
            if swapped:
                index_first = index_first + 2
                index_second = index_second + 2
            else:
                index_first = index_first + 1
                index_second = index_second + 1
        elif len(first) > len(second):
            index_first = index_first + 1
        else:
            index_second = index_second + 1

    # a letter left over at the end of the longer word is the one edit
    edits = edits + (len(first) - index_first) + (len(second) - index_second)
    return edits == 1


def _word_variants(tables: LookupTables, word: str) -> list:
    """
    The name words in the index that differ from a query word by one letter.

    Args:
        tables (LookupTables): The loaded tables.
        word (str): A normalized query word.

    Returns:
        list[str]: The neighbouring index words, empty for a word shorter than FUZZY_MIN_WORD_LENGTH.
    """

    if len(word) < FUZZY_MIN_WORD_LENGTH:
        return []
    variants = []
    for index_word in tables.persons_by_word:
        if one_edit_apart(word, index_word):
            variants.append(index_word)
    return variants


def _words_starting_with(tables: LookupTables, prefix: str, prefix_limit: int) -> list:
    """
    The name words in the index that start with a query word, for a word cut off at the cell border.

    Args:
        tables (LookupTables): The loaded tables.
        prefix (str): A normalized query word.
        prefix_limit (int): The shortest query word read this way, one of PREFIX_LIMITS.

    Returns:
        list[str]: The longer index words, empty for a word shorter than prefix_limit.
    """

    if len(prefix) < prefix_limit:
        return []
    longer_words = []
    index = bisect_left(tables.sorted_words, prefix)
    while index < len(tables.sorted_words) and tables.sorted_words[index].startswith(prefix):
        if tables.sorted_words[index] != prefix:
            longer_words.append(tables.sorted_words[index])
        index = index + 1
    return longer_words


def _cuts_into_words(tables: LookupTables, word: str, start: int) -> list:
    """
    Every way to cut a word, from a position on, into index words of GLUED_MIN_PART letters or more.

    Args:
        tables (LookupTables): The loaded tables.
        word (str): A normalized query word.
        start (int): Where in the word the cutting starts.

    Returns:
        list[list[str]]: The cuts, each a list of index words that spell the rest of the word.
    """

    cuts = []
    for end in range(start + GLUED_MIN_PART, len(word) + 1):
        part = word[start:end]
        if part not in tables.persons_by_word:
            continue
        if end == len(word):
            cuts.append([part])
            continue
        for rest in _cuts_into_words(tables, word, end):
            cuts.append([part] + rest)
    return cuts


def _split_glued_word(tables: LookupTables, word: str) -> list:
    """
    Reads one unknown word as name words written without spaces, when that reading is the only one.

    Measured on 6,000 real two-word names glued together: 5,978 cut one way and right, 22 cut
    several ways, none cut wrong. Several cuts with the fewest words are left alone.

    Args:
        tables (LookupTables): The loaded tables.
        word (str): A normalized query word.

    Returns:
        list[str]: The words in the order written, empty when the word is a known word, shorter
            than GLUED_MIN_LENGTH, cannot be cut, or cuts several ways.
    """

    if len(word) < GLUED_MIN_LENGTH or word in tables.persons_by_word:
        return []
    # shortcut: a word over 40 letters is not cut, the recursion would branch too much; raise when a longer glued name shows up
    if len(word) > 40:
        return []
    cuts = _cuts_into_words(tables, word, 0)
    if len(cuts) == 0:
        return []
    fewest = len(cuts[0])
    for cut in cuts:
        if len(cut) < fewest:
            fewest = len(cut)
    shortest_cuts = []
    for cut in cuts:
        if len(cut) == fewest:
            shortest_cuts.append(cut)
    if len(shortest_cuts) != 1:
        return []
    return shortest_cuts[0]


def _shortcut_search(tables: LookupTables, name: str, key: str) -> dict:
    """
    Search method for short codes: the same letters and digits, or a catalog shortcut that starts
    the reference.

    "A27" and "A-27" have the same compact key and count as an exact match. A reference such as
    "A27-H" starts with the compact key of the catalog shortcut "A-27"; that is a lead the finance
    team uses themselves, returned as "shortcut" for the caseworker to confirm. Only report C
    names are read as shortcuts, and only those of SHORTCUT_MIN_LENGTH letters and digits or more.

    Args:
        tables (LookupTables): The loaded tables.
        name (str): The original query.
        key (str): The normalized key of the query.

    Returns:
        dict: match_type is "exact", "shortcut" or "none".
    """

    compact = compact_key(name)
    compact_positions = tables.persons_by_compact.get(compact, [])
    if len(compact_positions) > 0:
        return {"query": name, "normalized_key": key, "match_type": "exact",
            "persons": _person_dicts(tables, compact_positions),
            "note": "the same letters and digits; spaces and punctuation differ"}

    shortcut_positions = []
    for position in tables.koststed_name_positions:
        shortcut = tables.persons[position]["compact"]
        if len(shortcut) < SHORTCUT_MIN_LENGTH:
            continue
        if len(compact) > len(shortcut) and compact.startswith(shortcut):
            shortcut_positions.append(position)

    if len(shortcut_positions) == 0 or len(shortcut_positions) > MAX_CANDIDATES:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    return {"query": name, "normalized_key": key, "match_type": "shortcut",
        "persons": _person_dicts(tables, shortcut_positions),
        "note": f"the catalog name is the start of the reference {name!r}. A suggestion to confirm, not a match"}


def _fuzzy_person_search(tables: LookupTables, name: str, key: str, tokens: list) -> dict:
    """
    Search method where one query word may be misspelled by one letter.

    Each query word in turn is replaced by its one-letter neighbours in the index while the other
    words must match exactly, so a typo in one word still finds the name. The result is never
    treated as proof: the caller presents it as a suggestion with both spellings.

    Args:
        tables (LookupTables): The loaded tables.
        name (str): The original query name.
        key (str): The normalized key of the query.
        tokens (list[str]): The words of the normalized key, two at least.

    Returns:
        dict: match_type is "fuzzy", "too_many" or "none"; "corrections" maps each misspelled
            query word to the index words it was read as.
    """

    fuzzy_positions = []
    corrections = {}
    for replace_index in range(len(tokens)):
        for variant in _word_variants(tables, tokens[replace_index]):
            variant_tokens = tokens[:replace_index] + [variant] + tokens[replace_index + 1:]
            for position in _persons_with_all_words(tables, variant_tokens):
                if position not in fuzzy_positions:
                    fuzzy_positions.append(position)
                read_as = corrections.setdefault(tokens[replace_index], [])
                if variant not in read_as:
                    read_as.append(variant)

    if len(fuzzy_positions) == 0:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    if len(fuzzy_positions) > MAX_CANDIDATES:
        return {"query": name, "normalized_key": key, "match_type": "too_many", "persons": [],
            "count": len(fuzzy_positions),
            "note": f"more than {MAX_CANDIDATES} names match when one word is read with one letter changed"}

    read_as_text = ", ".join(f"'{word}' read as {' or '.join(variants)}" for word, variants in corrections.items())
    return {"query": name, "normalized_key": key, "match_type": "fuzzy",
        "persons": _person_dicts(tables, sorted(fuzzy_positions)),
        "corrections": corrections,
        "note": f"one word differs by one letter: {read_as_text}. A suggestion to confirm, not a match"}


def _relaxed_person_search(tables: LookupTables, name: str, key: str, tokens: list) -> dict:
    """
    Third search method where one query word may be wrong or extra.

    Retries the word search once per query word with that word left out. Needs at least three
    query words. A single hit can serve as the resolution; several hits are candidates for the
    caseworker.

    Args:
        tables (LookupTables): The loaded tables.
        name (str): The original query name.
        key (str): The normalized key of the query.
        tokens (list[str]): The words of the normalized key.

    Returns:
        dict: match_type is "partial_relaxed", "too_many" or "none".
    """

    if len(tokens) < 3:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    relaxed_positions = []
    seen_persons = []
    for drop_index in range(len(tokens)):
        reduced_tokens = tokens[:drop_index] + tokens[drop_index + 1:]
        subset_positions = _persons_with_all_words(tables, reduced_tokens)

        # collect every hit once, even when several reduced queries find it
        for position in subset_positions:
            person = tables.persons[position]
            person_id = f"{person['name']}|{person['koststed']}"
            if person_id not in seen_persons:
                seen_persons.append(person_id)
                relaxed_positions.append(position)

    if len(relaxed_positions) == 0:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    if len(relaxed_positions) > MAX_CANDIDATES:
        return {"query": name, "normalized_key": key, "match_type": "too_many", "persons": [],
            "count": len(relaxed_positions),
            "note": f"more than {MAX_CANDIDATES} names match all but one query word"}

    return {"query": name, "normalized_key": key, "match_type": "partial_relaxed",
        "persons": _person_dicts(tables, relaxed_positions),
        "note": "these names match all but one query word"}


def _approximate_person_search(tables: LookupTables, name: str, key: str, tokens: list, prefix_limit: int) -> dict:
    """
    Sixth search method where every query word may be cut off or misspelled at the same time.

    Each query word is read three ways: as written, as the start of a longer name word (a name
    cut off at the cell border) and with one letter changed. A person whose name answers every
    query word is a candidate; from three words on, all but one is enough when nobody answers all.
    At least one word must be answered whole, as written or with one letter changed: a person
    reached through cut-off fragments alone is no lead. The result is never treated as proof: the
    caller presents it as a suggestion.

    Args:
        tables (LookupTables): The loaded tables.
        name (str): The original query name.
        key (str): The normalized key of the query.
        tokens (list[str]): The words of the normalized key, two at least.
        prefix_limit (int): The shortest query word read as cut off at this level.

    Returns:
        dict: match_type is "approximate", "too_many" or "none"; "corrections" maps each query
            word that was not read as written to how it was read.
    """

    # per query word: the index words it may be, and how each was read
    readings = []
    for token in tokens:
        read_as = {}
        if token in tables.persons_by_word:
            read_as[token] = "as written"
        for longer_word in _words_starting_with(tables, token, prefix_limit):
            read_as[longer_word] = "cut off"
        for variant in _word_variants(tables, token):
            if variant not in read_as:
                read_as[variant] = "one letter changed"
        readings.append(read_as)

    # how many query words each person answers, and how many of them as a whole word
    words_answered = {}
    whole_words_answered = {}
    for read_as in readings:
        positions_this_word = set()
        positions_whole = set()
        for index_word, how in read_as.items():
            positions_this_word = positions_this_word | tables.persons_by_word[index_word]
            if how != "cut off":
                positions_whole = positions_whole | tables.persons_by_word[index_word]
        for position in positions_this_word:
            words_answered[position] = words_answered.get(position, 0) + 1
        for position in positions_whole:
            whole_words_answered[position] = whole_words_answered.get(position, 0) + 1

    # two fragments meet in the wrong person too easily, so one whole word is required
    eligible = {}
    for position, answered in words_answered.items():
        if whole_words_answered.get(position, 0) > 0:
            eligible[position] = answered

    if len(eligible) == 0:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    best = max(eligible.values())
    needed = len(tokens)
    if len(tokens) >= 3:
        needed = len(tokens) - 1
    if best < needed:
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": []}

    positions = []
    for position in sorted(eligible):
        if eligible[position] == best:
            positions.append(position)

    if len(positions) > MAX_CANDIDATES:
        return {"query": name, "normalized_key": key, "match_type": "too_many", "persons": [],
            "count": len(positions),
            "note": f"more than {MAX_CANDIDATES} names match when every word is read loosely"}

    # the readings that led to the candidates, so the caseworker sees what was assumed
    corrections = {}
    for word_index in range(len(tokens)):
        used = []
        answered = False
        for index_word, how in readings[word_index].items():
            hits_candidate = False
            for position in positions:
                if position in tables.persons_by_word[index_word]:
                    hits_candidate = True
                    break
            if not hits_candidate:
                continue
            answered = True
            if how != "as written":
                used.append(f"{index_word} ({how})")
        if not answered:
            used.append("not in the name")
        if len(used) > 0:
            corrections[tokens[word_index]] = used

    read_as_text = ", ".join(f"'{word}' read as {' or '.join(hows)}" for word, hows in corrections.items())
    return {"query": name, "normalized_key": key, "match_type": "approximate",
        "persons": _person_dicts(tables, positions),
        "corrections": corrections,
        "note": f"every word read loosely, cut off or one letter changed: {read_as_text}. A suggestion to confirm, not a match"}


def lookup_person(name: str) -> dict:
    """
    Looks up a name among the persons of report A and the koststed names of report C, with six
    search methods.

    Exact: the whole normalized name matches, or the same letters and digits with other spacing
    and punctuation. Shortcut: a catalog shortcut starts the reference. Partial: every query word
    appears in the name, in any order, two words at least. Fuzzy: the same with one word
    misspelled by one letter. Relaxed: all but one query word appear, three words at least.
    Approximate, only when the five others find nothing: every word may be cut off or one letter
    off at the same time, tried per level of PREFIX_LIMITS, strictest first. A single unknown
    word that cuts into known name words in exactly one way is searched as those words.

    Args:
        name (str): The person name, reference or code as written on the invoice or the list.

    Returns:
        dict: match_type is "exact", "shortcut", "partial", "fuzzy", "partial_relaxed",
            "approximate", "none" or "too_many".
    """

    tables = get_tables()
    key = normalize_name(name)

    if key == "":
        message_note = "nothing left of the name after normalization"
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": [], "note": message_note}

    exact_positions = tables.persons_by_key.get(key, [])
    if len(exact_positions) > 0:
        return {"query": name, "normalized_key": key, "match_type": "exact", "persons": _person_dicts(tables, exact_positions)}

    shortcut_result = _shortcut_search(tables, name, key)
    if shortcut_result["match_type"] != "none":
        return shortcut_result

    tokens = key.split(" ")
    glued_note = None
    if len(tokens) == 1:
        # one unknown word can be a name written without spaces
        split_words = _split_glued_word(tables, tokens[0])
        if len(split_words) > 0:
            tokens = split_words
            key = normalize_name(" ".join(split_words))
            glued_note = f"read as {len(split_words)} words written together: {' '.join(split_words)}"
            exact_positions = tables.persons_by_key.get(key, [])
            if len(exact_positions) > 0:
                return {"query": name, "normalized_key": key, "match_type": "exact",
                    "persons": _person_dicts(tables, exact_positions), "note": glued_note}

    if len(tokens) < 2:
        message_note = "no exact match, and partial search needs at least two words"
        return {"query": name, "normalized_key": key, "match_type": "none", "persons": [], "note": message_note}

    result = _word_search(tables, name, key, tokens)
    if glued_note is not None:
        if "note" in result:
            result["note"] = glued_note + ". " + result["note"]
        else:
            result["note"] = glued_note
    return result


def _word_search(tables: LookupTables, name: str, key: str, tokens: list) -> dict:
    """
    The word-based search methods in order: partial, then fuzzy, relaxed and approximate when
    partial finds nothing.

    Args:
        tables (LookupTables): The loaded tables.
        name (str): The original query name.
        key (str): The normalized key of the query.
        tokens (list[str]): The words of the normalized key, two at least.

    Returns:
        dict: The result of the first method that answers, match_type "none" when none does.
    """

    partial_positions = _persons_with_all_words(tables, tokens)

    if len(partial_positions) == 0:
        fuzzy_result = _fuzzy_person_search(tables, name, key, tokens)
        if fuzzy_result["match_type"] != "none":
            return fuzzy_result
        relaxed_result = _relaxed_person_search(tables, name, key, tokens)
        if relaxed_result["match_type"] != "none":
            return relaxed_result
        for prefix_limit in PREFIX_LIMITS:
            approximate_result = _approximate_person_search(tables, name, key, tokens, prefix_limit)
            if approximate_result["match_type"] != "none":
                return approximate_result
        return approximate_result

    if len(partial_positions) > MAX_CANDIDATES:
        return {"query": name, "normalized_key": key, "match_type": "too_many", "persons": [],
            "count": len(partial_positions),
            "note": f"more than {MAX_CANDIDATES} names contain all the query words"}

    return {"query": name, "normalized_key": key, "match_type": "partial", "persons": _person_dicts(tables, partial_positions),
        "note": "candidates that contain all the query words - not exact matches"}


def find_names_in_text(text: str) -> list:
    """
    Finds the persons of report A whose name stands inside a free text.

    Every pair of neighbouring words in the normalized text is searched the way the partial
    lookup searches: a person whose name holds both words is a hit, so a middle name the text
    leaves out does not matter. A pair that hits more than MAX_CANDIDATES persons is too common to
    be a lead and is skipped. Koststed names are left out, since pairs of everyday words such as
    "seksjon for" would hit them constantly. Who the person is to the text is not decided here.

    Args:
        text (str): A free text from an invoice, for example a line's item name.

    Returns:
        list[dict]: One dict per person found, in the order of the text, with name, koststed and
            koststed_name. Empty when the text holds no known name.
    """

    tables = get_tables()
    words = normalize_words(text)
    found_positions = []
    for index in range(len(words) - 1):
        pair = [words[index], words[index + 1]]
        if pair[0] == pair[1]:
            continue
        person_positions = []
        for position in _persons_with_all_words(tables, pair):
            if tables.persons[position]["kind"] == "person":
                person_positions.append(position)
        if len(person_positions) > MAX_CANDIDATES:
            continue
        for position in person_positions:
            if position not in found_positions:
                found_positions.append(position)
    return _person_dicts(tables, found_positions)


def lookup_koststed(code: str) -> dict:
    """
    Looks up one koststed in report C, the authoritative catalog.

    Args:
        code (str): The koststed to look up, normally 8 digits.

    Returns:
        dict: status is "found", "not_in_catalog" or "invalid_format". Not in the catalog is not
        proof the code is invalid, it can be a retired code.
    """

    tables = get_tables()
    stripped_code = code.strip()

    if not _is_koststed(stripped_code):
        return {"query": stripped_code, "status": "invalid_format", "note": "a koststed is always exactly 8 digits"}

    if stripped_code not in tables.koststeder:
        return {"query": stripped_code, "status": "not_in_catalog",
            "note": "not in report C... Possibly a retired code, not proof it is invalid"}

    return {"query": stripped_code, "status": "found", "description": tables.koststeder[stripped_code]}


def lookup_ios_for_koststed(code: str) -> dict:
    """
    Lists every IO registered on one koststed in report B, ascending.

    For the manual search in the UI, not for the agent. One koststed can hold thousands of IOs,
    so the caller owns the scrolling.

    Args:
        code (str): The koststed, normally 8 digits.

    Returns:
        dict: status is "found", "no_ios" or "invalid_format", with the IOs and a count.
    """

    tables = get_tables()
    stripped_code = code.strip()

    if not _is_koststed(stripped_code):
        return {"query": stripped_code, "status": "invalid_format", "note": "a koststed is always exactly 8 digits"}

    ios = list(tables.ios_by_koststed.get(stripped_code, []))

    if len(ios) == 0:
        return {"query": stripped_code, "status": "no_ios", "count": 0, "ios": [],
            "note": "no IOs in report B are registered on this koststed"}

    return {"query": stripped_code, "status": "found", "count": len(ios), "ios": ios}


if __name__ == "__main__":

    started = time.perf_counter()
    tables = load_tables()
    load_seconds = time.perf_counter() - started

    counts = health()["table_counts"]
    assert counts["persons"] > 0 and counts["ios"] > 0 and counts["koststeder"] > 0, counts

    # round-trip the first row of each table through its lookup
    first_person = tables.persons[0]
    exact_result = lookup_person(first_person["name"])
    assert exact_result["match_type"] == "exact", exact_result["match_type"]
    found_names = []
    for person in exact_result["persons"]:
        found_names.append(person["name"])
    assert first_person["name"] in found_names

    first_io = next(iter(tables.ios))
    io_result = lookup_io(first_io)
    assert io_result["status"] in ("found", "found_unknown_koststed"), io_result["status"]
    if io_result["status"] == "found":
        assert io_result["koststed"] == tables.ios[first_io]["koststed"]

    first_koststed = next(iter(tables.koststeder))
    koststed_result = lookup_koststed(first_koststed)
    assert koststed_result["status"] == "found", koststed_result["status"]
    assert koststed_result["description"] == tables.koststeder[first_koststed]

    # one letter of tolerance: inserted, dropped, replaced, swapped; never zero or two edits
    assert one_edit_apart("morsund", "moursund") and one_edit_apart("moursund", "morsund")
    assert one_edit_apart("hansen", "hanson") and one_edit_apart("hansen", "hansne")
    assert one_edit_apart("hansen", "hansens") and one_edit_apart("hansens", "hansen")
    assert not one_edit_apart("hansen", "hansen") and not one_edit_apart("hansen", "hensan")
    assert not one_edit_apart("hansen", "hansenes") and not one_edit_apart("ab", "cd")
    assert _word_variants(tables, "abc") == []

    # the edge cases the API handled
    assert lookup_person("...")["match_type"] == "none"
    assert lookup_person("xq0w0")["match_type"] == "none"
    assert lookup_person("xq0w0 xq0w1")["match_type"] == "none"
    assert lookup_koststed("123")["status"] == "invalid_format"
    assert lookup_ios_for_koststed("123")["status"] == "invalid_format"
    assert lookup_io("600000000")["format_valid"] is True

    # a Norwegian Excel export: comma header line, semicolon rows, names as "Etternavn, Fornavn"
    import tempfile
    with tempfile.TemporaryDirectory() as temp_dir:
        export_path = Path(temp_dir) / "a.csv"
        export_text = "Navn ,Koststedsnr.,Koststedsnavn\r\nEtternavn, Fornavn;10000001;Enhet en;;\r\nAnnen, Person Mellom;10000002;;;\r\n"
        export_path.write_text(export_text, encoding="utf-8-sig")
        export_rows = read_rows(export_path, HEADER_A)
        assert export_rows[0] == ["Etternavn, Fornavn", "10000001", "Enhet en"], export_rows[0]
        assert export_rows[1] == ["Annen, Person Mellom", "10000002"], export_rows[1]

    # made-up tables: a shortcut in the catalog meets the references the list writes it in
    made_up = LookupTables()
    load_persons([["Etternavn, Fornavn", "10000001", "Enhet en"], ["Xyz, Fornavn", "10000002", "Enhet to"]], made_up)
    load_koststeder([["26270000", "A-27"], ["26280000", "Seksjon for test"]], made_up)
    load_koststed_names(made_up)
    made_up.sorted_words = sorted(made_up.persons_by_word)
    _TABLES = made_up
    shortcut_hit = lookup_person("A27-H")
    assert shortcut_hit["match_type"] == "shortcut", shortcut_hit
    assert [hit["koststed"] for hit in shortcut_hit["persons"]] == ["26270000"], shortcut_hit
    assert lookup_person("A27")["match_type"] == "exact"
    assert lookup_person("a 27")["match_type"] == "exact"
    assert lookup_person("B27-H")["match_type"] == "none"
    assert lookup_person("A2")["match_type"] == "none"
    assert lookup_person("Fornavn Etternavn")["match_type"] == "exact"
    # a name written without the space is cut into its words, in either order, when the cut is the only one
    glued_hit = lookup_person("FornavnEtternavn")
    assert glued_hit["match_type"] == "exact" and "written together" in glued_hit["note"], glued_hit
    assert [hit["koststed"] for hit in glued_hit["persons"]] == ["10000001"], glued_hit
    assert lookup_person("etternavnfornavn")["match_type"] == "exact"
    assert [hit["koststed"] for hit in lookup_person("Fornavnxyz")["persons"]] == ["10000002"]
    assert lookup_person("Fornavn")["match_type"] == "none" and lookup_person("Xyzab")["match_type"] == "none"
    assert _split_glued_word(made_up, "fornavnetternavn") == ["fornavn", "etternavn"]
    assert _split_glued_word(made_up, "etternavn") == [] and _split_glued_word(made_up, "fornavnq") == []
    # the sixth method: a cut-off surname and a typo in the same name, a suggestion only
    approximate_hit = lookup_person("Fornavm Etter")
    assert approximate_hit["match_type"] == "approximate", approximate_hit
    assert [hit["koststed"] for hit in approximate_hit["persons"]] == ["10000001"], approximate_hit
    assert approximate_hit["corrections"] == {"fornavm": ["fornavn (one letter changed)"], "etter": ["etternavn (cut off)"]}, approximate_hit
    three_words = lookup_person("Fornavn Etter Ekstra")
    assert three_words["match_type"] == "approximate" and three_words["corrections"]["ekstra"] == ["not in the name"], three_words
    assert lookup_person("Fornavn Et")["match_type"] == "approximate"
    assert lookup_person("Fornavn E")["match_type"] == "none"
    assert lookup_person("Xq Etter")["match_type"] == "none"
    # fragments alone never match: both words cut off
    assert lookup_person("Forn Etter")["match_type"] == "none"
    assert _words_starting_with(made_up, "et", 2) == ["etternavn"] and _words_starting_with(made_up, "et", 3) == []
    # the levels: the 5-letter fragment answers at the first level, so the 2-letter one is never tried
    staged = lookup_person("Fornavn Etter Xy")
    assert [hit["koststed"] for hit in staged["persons"]] == ["10000001"], staged
    assert health()["table_counts"]["persons"] == 2
    _TABLES = tables

    print(f"persons:    {counts['persons']} rows ({tables.skipped_names} unusable name rows skipped)")
    print(f"ios:        {counts['ios']} rows ({tables.unknown_ios} with unknown koststed)")
    print(f"koststeder: {counts['koststeder']} rows (skipped values: {tables.skipped_koststeder})")
    print(f"loaded in {load_seconds:.2f} s")
    print("lookup_data self-check passed")
