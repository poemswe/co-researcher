# MIT License
#
# Copyright (c) 2026 Poe Poe / co-researcher contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT
# WARRANTY OF ANY KIND. See the MIT License for details.
#
# Original to this repository.

"""Verify that each claim's supporting quote is genuinely in its cited source.

The agent supplies claims.json entries {claim, paper_id, citation,
supporting_quote, role?}; this gate proves the quote exists in
papers/{paper_id}/fulltext.md
(or abstract.md), flags quotes missing the claim's numbers, and — given
--synthesis — hard-fails every cited source without a text- and
citation-matching claim entry, so the gate cannot be starved of input. Quote
search uses character coverage to find candidates, then rejects meaningful
wording differences while allowing recognizable PDF extraction artifacts.
Citation identities are bound to trusted corpus author/year metadata or, for
numeric styles, to an ordered bibliography supplied with --references.

Exit 0 only when every claim is verified or verified as background; unresolved
review flags and source, quote, or coverage failures return nonzero.
"""

# /// script
# requires-python = ">=3.10"
# ///

import argparse
import collections
import difflib
import itertools
import json
import pathlib
import re
import sys
import unicodedata

_QUOTE_MATCH_THRESHOLD = 0.90
_COVERAGE_MATCH_THRESHOLD = 0.80
_MIN_QUOTE_CHARS = 40
_MIN_QUOTE_WORDS = 8

_CHAR_MAP = str.maketrans({
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "–": "-", "—": "-", "−": "-", "­": "",
})

_MEANINGFUL_SYMBOLS = frozenset("%<>=≤≥±")
_GAP_POLARITY_RE = re.compile(
    r"\b(?:not|no|never|neither|without|increase[ds]?|decrease[ds]?|"
    r"reduce[ds]?|raise[ds]?|lower(?:ed|s)?|improve[ds]?|worsen(?:ed|s)?)\b"
    r"|[%<>=\u2264\u2265\u00b1]")
_PAGE_GAP_RE = re.compile(
    r"(?:(?:running\s+header\s+)?page\s+|p\.\s*)"
    r"\d+(?:\s+of\s+\d+)?$")
_AUTHOR_HEADER_RE = re.compile(
    r"(?P<author>.+?\bet\s+al\.?)\s+(?:19|20)\d{2}(?:\s+\d+)?$")
_LOWERCASE_ET_AL_HEADER_RE = re.compile(
    r"\s*[^\W\d_]+\s+et\s+al\.?\s*", re.IGNORECASE | re.UNICODE)


def normalize_text(text: str) -> str:
  text = unicodedata.normalize("NFKC", text).translate(_CHAR_MAP)
  text = re.sub(r"(\w)-\s+(\w)", r"\1\2", text)
  return re.sub(r"\s+", " ", text.lower()).strip()


def _coverage(matcher: difflib.SequenceMatcher, quote_len: int) -> float:
  matched = sum(b.size for b in matcher.get_matching_blocks())
  return matched / quote_len if quote_len else 0.0


def _best_window(quote: str, source: str) -> tuple[float, str, int]:
  qlen = len(quote)
  step = max(1, qlen // 2)
  # A repeated header can expand the real source span beyond 1.5x the quote.
  # A 2x window guarantees one sampled window contains any span up to 1.5x.
  wlen = qlen * 2
  matcher = difflib.SequenceMatcher(autojunk=False)
  matcher.set_seq2(quote)
  prefilter = 2 * _QUOTE_MATCH_THRESHOLD * qlen / (wlen + qlen)
  best_cov, best_win, best_start = 0.0, source[:wlen], 0
  for start in range(0, max(1, len(source) - qlen + 1), step):
    window = source[start:start + wlen]
    matcher.set_seq1(window)
    if matcher.real_quick_ratio() < prefilter:
      continue
    if matcher.quick_ratio() < prefilter:
      continue
    cov = _coverage(matcher, qlen)
    if cov > best_cov:
      best_cov, best_win, best_start = cov, window, start
  return best_cov, best_win, best_start


def _numbers_grounded(quote: str, source: str, locate) -> bool:
  """Every quote number must equal the complete source token it aligns to.

  `locate(qs, qe)` returns the absolute source position of the quote number at
  [qs, qe), or None if it does not align to one contiguous source region. The
  source token spanning that position must equal the quote's number. This
  blocks every number-fabrication class seen so far — swap, neighbour, digit
  subset/superset (`18` vs `108`/`118`/`181`), decimal shift (`2.5` vs `12.5`,
  `5` vs `.5`), and sign flip (`18` vs `-18`) — on both the exact and fuzzy
  paths. Years and ranges are substantive and follow the same rule.
  """
  for qs, qe, qtok in extract_number_spans(quote):
    pos = locate(qs, qe)
    if pos is None or _source_number_covering(source, pos) != qtok:
      return False
  return True


def _window_locator(quote: str, window: str, offset: int):
  """Map a quote span to its absolute source position via quote↔window blocks."""
  blocks = difflib.SequenceMatcher(
      None, quote, window, autojunk=False).get_matching_blocks()

  def locate(qs, qe):
    for b in blocks:
      if b.a <= qs and qe <= b.a + b.size:
        return offset + b.b + (qs - b.a)
    return None
  return locate


def _has_meaningful_text(text: str) -> bool:
  return any(char.isalnum() or char in _MEANINGFUL_SYMBOLS for char in text)


def _is_structured_artifact_gap(text: str) -> bool:
  gap = text.strip(" \t\n.,;:()[]{}-–—")
  if not _has_meaningful_text(gap):
    return True
  if "|" in gap or len(gap) > 180 or _GAP_POLARITY_RE.search(gap):
    return False
  if _PAGE_GAP_RE.fullmatch(gap):
    return True
  header = _AUTHOR_HEADER_RE.fullmatch(gap)
  if not header:
    return False
  author = header.group("author")
  return (_valid_author_label(author)
          or bool(_LOWERCASE_ET_AL_HEADER_RE.fullmatch(author)))


def _aligned_source_span(quote: str, window: str, offset: int) -> tuple[int, int]:
  blocks = [b for b in difflib.SequenceMatcher(
      None, quote, window, autojunk=False).get_matching_blocks() if b.size]
  return offset + blocks[0].b, offset + blocks[-1].b + blocks[-1].size


def _authentic_alignment(quote: str, window: str) -> bool:
  """Reject wording changes while tolerating source-side PDF artifacts.

  Coverage alone is asymmetric: deleting `not` or `%` from a source can still
  give a quote 100% coverage. This opcode check rejects every meaningful
  quote-side edit and every meaningful source insertion inside the aligned
  passage unless the insertion has a recognizable page/header marker.
  Context before and after the aligned quote is ignored.
  """
  matcher = difflib.SequenceMatcher(None, quote, window, autojunk=False)
  blocks = [b for b in matcher.get_matching_blocks() if b.size]
  if not blocks:
    return False
  source_start = blocks[0].b
  source_end = blocks[-1].b + blocks[-1].size
  for tag, q1, q2, s1, s2 in matcher.get_opcodes():
    if tag == "equal":
      continue
    if tag == "insert" and (s2 <= source_start or s1 >= source_end):
      continue
    quote_gap = quote[q1:q2]
    source_gap = window[s1:s2]
    if _has_meaningful_text(quote_gap):
      return False
    if (source_start < s2 and s1 < source_end
        and not _is_structured_artifact_gap(source_gap)):
      return False
  return True


def find_quote(quote: str, source: str) -> dict:
  """Locate the quote in the source: exact, fuzzy window, or per-sentence.

  Per-sentence fallback accepts a multi-sentence quote only when its sentences
  match in source order within 3x the quote's length — generous enough for one
  mid-quote PDF artifact (a page header, caption), tight enough to reject
  sentences stitched from distant sections.
  """
  idx = source.find(quote)
  if idx != -1 and _numbers_grounded(quote, source, lambda qs, qe: idx + qs):
    return {"coverage": 1.0, "window": quote, "method": "exact",
            "start": idx, "end": idx + len(quote)}
  cov, window, start = _best_window(quote, source)
  if (cov >= _QUOTE_MATCH_THRESHOLD and _authentic_alignment(quote, window)
      and _numbers_grounded(
          quote, source, _window_locator(quote, window, start))):
    match_start, match_end = _aligned_source_span(quote, window, start)
    return {"coverage": cov, "window": window, "method": "fuzzy",
            "start": match_start, "end": match_end}
  sentences = [s for s in re.split(r"(?<=[.!?])\s+", quote) if s]
  if len(sentences) >= 2 and all(len(s) >= 20 for s in sentences):
    per = [find_quote(s, source) for s in sentences]
    if all(p["method"] is not None for p in per):
      starts = [p["start"] for p in per]
      ends = [p["end"] for p in per]
      span = max(ends) - min(starts)
      gaps = [source[ends[i]:starts[i + 1]] for i in range(len(per) - 1)]
      non_overlapping = all(ends[i] <= starts[i + 1]
                            for i in range(len(per) - 1))
      if (non_overlapping and span <= 3 * len(quote)
          and all(_is_structured_artifact_gap(gap) for gap in gaps)):
        worst = min(per, key=lambda p: p["coverage"])
        return {"coverage": worst["coverage"],
                "window": source[min(starts):max(ends)],
                "method": "per_sentence", "start": min(starts),
                "end": max(ends)}
  return {"coverage": cov, "window": window, "method": None,
          "start": start, "end": None}


def _boundary_context_risks(source: str, start: int, end: int) -> list[str]:
  """Flag nearby polarity that an exact excerpt may have trimmed away."""
  before = source[max(0, start - 60):start]
  after = source[end:end + 60]
  risks = []
  if re.search(r"\b(?:not|no|never|neither|without)\s+(?:\w+\s+){0,3}$",
               before):
    risks.append("leading_negation_context")
  if re.match(r"^(?:\W*\w+\s+){0,2}(?:not|never|without)\b", after):
    risks.append("trailing_negation_context")
  return risks


_STOPWORDS = frozenset("""
a about after all also among an and any are as at be been between both but
by can could did do does during each few for from further had has have how
if in into is it its more most no nor not of on or other our over same
should so some such than that the their then there these they this those
through to under until up very was we were what when where which while who
will with would
study studies results result findings finding suggests suggested data
showed shown show analysis analyses effect effects outcome outcomes
significant significantly participants patients group groups trial trials
research paper authors evidence
""".split())

_NUMBER_RE = re.compile(
    r"(?<![\w.])[-+]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)")


def _norm_num(token: str) -> str:
  return token.replace(",", "")


def extract_number_spans(text: str) -> list[tuple[int, int, str]]:
  """(start, end, normalized token) per number.

  Tokens keep a leading sign and decimals (`-18`, `.5`, `12.5`) so grounding
  compares whole numbers, not digit fragments. Every numeric token is
  substantive. Callers must remove parsed citation spans before enumeration;
  no temporal grammar is allowed to waive a grounding obligation.
  """
  spans = []
  for m in _NUMBER_RE.finditer(text):
    plain = _norm_num(m.group())
    spans.append((m.start(), m.end(), plain))
  return spans


def _source_number_covering(source: str, pos: int) -> str | None:
  """The complete source number token spanning position `pos`, normalized.

  Uses the same tokenizer as the quote, so `18` cannot match a source `118`,
  `-18`, or the `.5` of `12.5` — the full aligned source token must equal the
  quote's number, not merely contain its digits.
  """
  lo = max(0, pos - 24)
  for m in _NUMBER_RE.finditer(source[lo:pos + 24]):
    if m.start() <= pos - lo < m.end():
      return _norm_num(m.group())
  return None


def extract_numbers(text: str) -> list[str]:
  """Return normalized numeric tokens in occurrence order, with duplicates."""
  return [plain for _, _, plain in extract_number_spans(text)]


_NON_PROSE_TOKEN_RE = re.compile(
    r"`[^`]*`|\S*[a-z]\S*/\S*|\S*/\S*[a-z]\S*")


_COUNTED_NUMBER_RE = re.compile(
    r"(?<![\w.])([-+]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+))\s+([a-z]+)")


def _number_bindings(text: str) -> list[tuple[str, str]]:
  """(number, counted word) pairs such as ("40", "adult") in prose."""
  return [(_norm_num(number), word.rstrip("s"))
          for number, word in _COUNTED_NUMBER_RE.findall(
              _NON_PROSE_TOKEN_RE.sub(" ", text))
          if word not in _STOPWORDS]


def _misbound_numbers(text: str, reference: set[tuple[str, str]]) -> list[str]:
  """Numbers the reference ties to a different counted word."""
  counted = {word for _, word in reference}
  bound = {number for number, _ in reference}
  return [number for number, word in _number_bindings(text)
          if word in counted and number in bound
          and (number, word) not in reference]


def _prose_numbers(text: str) -> list[str]:
  """Numbers in prose, ignoring code spans and path, URL, or DOI tokens."""
  return extract_numbers(_NON_PROSE_TOKEN_RE.sub(" ", text))


def extract_words(text: str) -> list[str]:
  words = []
  for word in re.findall(r"[a-z]+", normalize_text(text)):
    if len(word) > 3 and word not in _STOPWORDS and word not in words:
      words.append(word)
  return words


def sanitize_id(identifier: str) -> str:
  safe = re.sub(r"[^A-Za-z0-9._-]", "_", identifier)
  return re.sub(r"^\.+", "_", safe) or "_"


def _read_json(path: pathlib.Path, label: str):
  try:
    return json.loads(path.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as err:
    sys.exit(f"Cannot read {label} file {path}: {err}")


def _record_ids(record: dict) -> set[str]:
  values = [record.get("key"), *(record.get("ids") or {}).values()]
  return {sanitize_id(str(value).removeprefix("https://doi.org/"))
          for value in values if value}


def _corpus_records(workspace) -> list[dict]:
  path = pathlib.Path(workspace) / "corpus.json"
  records = _read_json(path, "corpus")
  if not isinstance(records, list) or not all(
      isinstance(record, dict) for record in records):
    sys.exit("corpus.json must be a JSON array of objects")
  return records


class CorpusIndex:
  """A validation-local view. Keep all rows for ambiguous sanitized IDs."""

  def __init__(self, records: list[dict]):
    self.records = records
    self._rows: dict[str, list[int]] | None = None

  def _positions(self) -> dict[str, list[int]]:
    # A malformed ID must not interrupt adapters that never look one up.
    if self._rows is None:
      rows: dict[str, list[int]] = {}
      for i, record in enumerate(self.records):
        for identifier in _record_ids(record):
          rows.setdefault(identifier, []).append(i)
      self._rows = rows
    return self._rows

  def matches(self, paper_id: str) -> list[dict]:
    rows = self._positions().get(sanitize_id(paper_id), ())
    return [self.records[i] for i in rows]

  def with_source_scopes(self, source_scopes: dict[str, str]) -> "CorpusIndex":
    """Only fulltext changes, so the copy can use the same row positions."""
    if not isinstance(source_scopes, dict) or not all(
        isinstance(identifier, str) and scope in {"abstract", "fulltext"}
        for identifier, scope in source_scopes.items()):
      raise ValueError("source scopes must be exact abstract or fulltext values")
    enriched = [dict(record) for record in self.records]
    for record in enriched:
      record.pop("fulltext", None)
    positions = self._positions()
    for identifier, scope in source_scopes.items():
      marker = "abstract-only" if scope == "abstract" else "fulltext"
      for i in positions.get(identifier, ()):
        if enriched[i].setdefault("fulltext", marker) != marker:
          raise ValueError("conflicting source scopes for trusted aliases")
    scoped = CorpusIndex(enriched)
    scoped._rows = positions
    return scoped


def _index_corpus(records: list[dict] | CorpusIndex) -> CorpusIndex:
  return records if isinstance(records, CorpusIndex) else CorpusIndex(records)


def _record_for_paper_id(
    records: list[dict] | CorpusIndex, paper_id: str,
) -> dict | None:
  matches = _index_corpus(records).matches(paper_id)
  return matches[0] if matches else None


_NAME_PARTICLES = frozenset(
    "al da de del della der di dos du la le van von".split())
_NAME_SUFFIXES = frozenset("jr sr ii iii iv v".split())


def _is_name_suffix(part: str) -> bool:
  key = _author_key(part).replace(" ", "")
  if key in _NAME_SUFFIXES:
    return True
  letters = [char for char in unicodedata.normalize("NFKC", part)
             if char.isalpha()]
  return (len(letters) == 1
          and (letters[0].isupper() or letters[0].islower()))


def _name_aliases(name: str) -> set[str]:
  """Trusted full-name and surname aliases for an in-text first author."""
  normalized = _author_key(name)
  if not normalized:
    return set()
  if "," in name:
    surname = _author_key(name.split(",", 1)[0])
  else:
    raw_parts = name.strip().split()
    end = len(raw_parts)
    if end > 1 and _is_name_suffix(raw_parts[-1]):
      end -= 1
    surname_parts = [raw_parts[end - 1]]
    cursor = end - 2
    while cursor >= 0 and _author_key(raw_parts[cursor]) in _NAME_PARTICLES:
      surname_parts.insert(0, raw_parts[cursor])
      cursor -= 1
    surname = _author_key(" ".join(surname_parts))
  return {normalized, surname}


def _author_year_binding_matches(key: str, record: dict) -> bool:
  _, author, year = key.split(":", 2)
  if str(record.get("year") or "").lower() != year.rstrip("abcdefghijklmnopqrstuvwxyz"):
    return False
  authors = record.get("authors") or []
  if not authors:
    return False
  aliases = _name_aliases(authors[0])
  for alias in aliases:
    if author == alias:
      return True
    if not author.startswith(alias + " "):
      continue
    suffix = author[len(alias):].strip()
    if suffix == "et al" or suffix.startswith("and "):
      return True
  return False


def _author_year_is_ambiguous(key: str, records: list[dict]) -> bool:
  """An unsuffixed author-year key that fits several unexcluded papers."""
  if key[-1].isalpha():
    return False
  return sum(
      1 for record in records
      if (record.get("screening") or {}).get("status") != "excluded"
      and _author_year_binding_matches(key, record)
      and _coauthor_fits(key, record)) > 1


def _coauthor_fits(key: str, record: dict) -> bool:
  """A cited "X and Y" names the record's second author as Y."""
  author = key.split(":", 2)[1]
  if " and " not in author:
    return True
  coauthor = author.split(" and ", 1)[1]
  authors = record.get("authors") or []
  return len(authors) > 1 and coauthor in _name_aliases(authors[1])


def _normalized_tokens(text: str) -> str:
  folded = unicodedata.normalize("NFKC", text).casefold()
  return " ".join("".join(char if char.isalnum() else " " for char in folded).split())


def _unique_match(matches: list[dict]) -> tuple[dict | None, str | None]:
  if not matches:
    return None, "reference_not_found"
  if len(matches) != 1:
    return None, "reference_ambiguous"
  return matches[0], None


def _reference_record(item, records: list[dict]) -> tuple[dict | None, str | None]:
  doi = title = None
  if isinstance(item, dict):
    doi, title = item.get("doi"), item.get("title")
  elif isinstance(item, str):
    match = re.search(r"10\.\d{4,9}/[^\s\"'<>]+", item)
    doi = match.group(0).rstrip(".,;:)]}") if match else None
    title = None if doi else item
  if doi:
    needle = doi.removeprefix("https://doi.org/").lower()
    return _unique_match([record for record in records
      if (record.get("ids") or {}).get("doi", "").lower() == needle])
  if title:
    reference = f" {_normalized_tokens(title)} "
    matches = [record for record in records
      if (needle := _normalized_tokens(record.get("title") or ""))
      and f" {needle} " in reference]
    return _unique_match(matches)
  return None, "reference_not_found"


def _numeric_reference_map_from_items(
    items: list | None, records: list[dict],
) -> dict[str, dict]:
  if items is None:
    return {}
  if not isinstance(items, list):
    raise ValueError("references JSON must be an ordered array")
  mapping = {}
  for index, item in enumerate(items, 1):
    record, reason = _reference_record(item, records)
    mapping[f"number:{index}"] = record if record is not None else {"_binding_error": reason}
  return mapping


def _numeric_reference_map(path: str | None,
                           records: list[dict]) -> dict[str, dict]:
  if path is None:
    return {}
  items = _read_json(pathlib.Path(path), "references")
  try:
    return _numeric_reference_map_from_items(items, records)
  except ValueError as exc:
    sys.exit(str(exc))


def load_source(workspace: pathlib.Path, paper_id: str):
  papers_dir = (pathlib.Path(workspace) / "papers").resolve()
  paper_dir = (papers_dir / sanitize_id(paper_id)).resolve()
  if not paper_dir.is_relative_to(papers_dir):
    return None
  for name, scope in (("fulltext.md", "fulltext"), ("abstract.md", "abstract")):
    path = paper_dir / name
    if path.exists():
      return path.read_text(encoding="utf-8"), scope
  return None


def _words_in(quote_words: set, word: str) -> bool:
  return (word in quote_words or word + "s" in quote_words
          or word.rstrip("s") in quote_words)


def _anchor_check(claim_norm: str, quote_norm: str) -> tuple[dict, bool]:
  quote_numbers = collections.Counter(extract_numbers(quote_norm))
  quote_words = set(re.findall(r"[a-z]+", quote_norm))
  numbers = extract_numbers(claim_norm)
  words = extract_words(claim_norm)
  numbers_found = []
  numbers_missing = []
  misbound = collections.Counter(
      _misbound_numbers(claim_norm, set(_number_bindings(quote_norm))))
  for number in numbers:
    if misbound[number]:
      numbers_missing.append(number)
      misbound[number] -= 1
    elif quote_numbers[number]:
      numbers_found.append(number)
      quote_numbers[number] -= 1
    else:
      numbers_missing.append(number)
  anchors = {
      "numbers_found": numbers_found,
      "numbers_missing": numbers_missing,
      "words_found": [w for w in words if _words_in(quote_words, w)],
      "words_missing": [w for w in words if not _words_in(quote_words, w)],
  }
  numbers_ok = not numbers or not anchors["numbers_missing"]
  return anchors, numbers_ok


def _title_of(source: str) -> str:
  lines = source.lstrip().splitlines()[:12] if source.strip() else []
  for index, line in enumerate(lines):
    stripped = line.strip()
    if stripped.startswith("#"):
      return normalize_text(stripped.lstrip("# "))
    if not stripped.startswith("**"):
      continue
    title_lines = [stripped.removeprefix("**")]
    if stripped.endswith("**") and len(stripped) > 4:
      return normalize_text(title_lines[0].removesuffix("**"))
    for continuation in lines[index + 1:index + 5]:
      title_lines.append(continuation.strip())
      if continuation.strip().endswith("**"):
        return normalize_text(" ".join(title_lines).removesuffix("**"))
    break
  return ""


def _load_normalized(workspace, paper_id: str, cache):
  """(raw, normalized, scope) for a paper, or None; memoized per run."""
  if cache is not None and paper_id in cache:
    return cache[paper_id]
  loaded = load_source(workspace, paper_id)
  entry = (loaded[0], normalize_text(loaded[0]), loaded[1]) if loaded else None
  if cache is not None:
    cache[paper_id] = entry
  return entry


def _check_entry_loaded(entry: dict, loaded) -> dict:
  """Run the quote/anchor algorithm against one already-loaded source."""
  result = {"claim": entry.get("claim"), "paper_id": entry.get("paper_id"),
            "citation": entry.get("citation"),
            "supporting_quote": entry.get("supporting_quote"),
            "status": None, "source_scope": None, "quote_match_ratio": None,
            "matched": None, "best_window": None, "quote_is_title": False,
            "context_risks": [], "anchors": None}
  if loaded is None:
    result["status"] = "source_missing"
    return result
  source_raw, source_norm, scope = loaded
  result["source_scope"] = scope
  quote_text = entry.get("supporting_quote") or ""
  quote_norm = normalize_text(quote_text)
  if not quote_norm:
    result["status"] = "no_quote"
    return result
  if (len(quote_norm) < _MIN_QUOTE_CHARS
      or len(quote_norm.split()) < _MIN_QUOTE_WORDS):
    result["status"] = "quote_too_short"
    return result
  match = find_quote(quote_norm, source_norm)
  result["quote_match_ratio"] = round(match["coverage"], 2)
  result["matched"] = match["method"]
  if match["method"] is None:
    result["status"] = "fabricated_quote"
    result["best_window"] = match["window"]
    return result
  claim_text = entry.get("claim") or ""
  claim_without_citations = _strip_citations(
      claim_text, _citation_records(claim_text))
  quote_without_citations = _strip_citations(
      quote_text, _citation_records(quote_text))
  anchors, numbers_ok = _anchor_check(
      normalize_text(claim_without_citations),
      normalize_text(quote_without_citations))
  result["anchors"] = anchors
  result["context_risks"] = [
      *_boundary_context_risks(source_norm, match["start"], match["end"]),
      *_polarity_risks(normalize_text(claim_without_citations),
                       normalize_text(quote_without_citations))]
  title = _title_of(source_raw)
  if title and find_quote(quote_norm, title)["method"] is not None:
    result["quote_is_title"] = True
    result["status"] = "needs_review"
    return result
  if not numbers_ok or result["context_risks"]:
    result["status"] = "needs_review"
  else:
    result["status"] = ("background" if entry.get("role") == "background"
                        else "verified")
  return result


def check_entry(entry: dict, workspace, source_cache=None) -> dict:
  loaded = _load_normalized(workspace, entry.get("paper_id") or "",
                            source_cache)
  return _check_entry_loaded(entry, loaded)


_YEAR = r"(?:19|20)\d{2}[a-z]?"
_LOCATOR = r"(?:,\s*(?:pp?\.?\s*)?\d+(?:\s*[-\u2013\u2014]\s*\d+)?)?"
_IDENTIFIER = (r"(?:,\s*(?i:pmid:?\s*\d+|pmcid:?\s*pmc\d+|doi:?\s*10\.\S+"
               r"|arxiv:?\s*\S+))*")
_PAREN_RE = re.compile(r"\((?P<body>[^()]*)\)")
_PAREN_AUTHOR_YEAR_RE = re.compile(
    rf"^(?P<author>.+),\s*(?P<year>{_YEAR}){_LOCATOR}{_IDENTIFIER}$")
_LETTER = r"[^\W\d_]"
_NAME_TOKEN = rf"{_LETTER}+(?:['’\-]{_LETTER}+)*"
_NAME_TOKEN_RE = re.compile(_NAME_TOKEN, re.UNICODE)
_SURNAME_TOKEN = _NAME_TOKEN
_PARTICLE = r"(?i:al|da|de|del|della|den|der|di|dos|du|la|le|van|von)"
_SURNAME = (rf"(?:{_PARTICLE}\s+){{0,3}}"
            rf"{_NAME_TOKEN}(?:\s+{_NAME_TOKEN})?")
_NARRATIVE_RE = re.compile(
    rf"\b(?P<author>{_SURNAME}(?:\s+et\s+al\.?|"
    rf"\s+(?:and|&)\s+{_SURNAME})?)\s+"
    rf"\((?P<year>{_YEAR}){_LOCATOR}{_IDENTIFIER}\)")
_NUMERIC_CITATION_RE = re.compile(
    r"\[(?P<body>\d+(?:\s*(?:,|[-\u2013\u2014])\s*\d+)*)\]")
_ABSTRACT_TAG_RE = re.compile(r"\[abstract-only\]", re.IGNORECASE)
_INTERNAL_NAME_PUNCTUATION = frozenset({"'", "’", "-"})
_NARRATIVE_RESERVED_PREFIXES = frozenset(
    "and as both but by et from see to unlike whereas when while with".split())

_HARD_FAILS = ("needs_review", "source_missing", "no_quote", "quote_too_short",
               "fabricated_quote", "uncovered_claim", "invalid_binding")


def _name_tokens(text: str) -> list[str]:
  return _NAME_TOKEN_RE.findall(unicodedata.normalize("NFKC", text))


def _author_key(author: str) -> str:
  author = unicodedata.normalize("NFKC", author).casefold().replace(
      "&", " and ")
  pieces = [re.sub(r"['’\-]+", " ", token)
            for token in _name_tokens(author)]
  return re.sub(r"\s+", " ", " ".join(pieces)).strip()


def _valid_author_label(author: str) -> bool:
  """Distinguish citation names from prose without laundering case."""
  if not author:
    return False
  for index, char in enumerate(author):
    if unicodedata.category(char).startswith("L"):
      continue
    if unicodedata.category(char).startswith("M"):
      if index == 0 or not (unicodedata.category(author[index - 1]).startswith("L")
                            or unicodedata.category(author[index - 1]).startswith("M")):
        return False
      continue
    if char.isspace():
      continue
    if char in _INTERNAL_NAME_PUNCTUATION:
      if index == 0 or index == len(author) - 1:
        return False
      if not unicodedata.category(author[index - 1]).startswith(("L", "M")):
        return False
      if not unicodedata.category(author[index + 1]).startswith("L"):
        return False
      continue
    if char == "&":
      if index == 0 or index == len(author) - 1:
        return False
      continue
    if char == ".":
      stripped = author.rstrip()
      if (index != len(stripped) - 1
          or not stripped.casefold().endswith("et al.")):
        return False
      continue
    return False
  tokens = _name_tokens(author)
  if not tokens:
    return False
  named = 0
  for token in tokens:
    components = re.split(r"['’\-]+", token)
    component_is_name = False
    for component in components:
      if component.casefold() in _NAME_PARTICLES | {"and", "et", "al"}:
        continue
      first = next((char for char in component
                    if unicodedata.category(char).startswith("L")), None)
      if first is None or first.islower():
        return False
      component_is_name = True
    if component_is_name:
      named += 1
  return named > 0


def _valid_narrative_author_label(author: str) -> bool:
  return (_valid_author_label(author)
          and bool(_name_tokens(author))
          and _name_tokens(author)[0].casefold()
          not in _NARRATIVE_RESERVED_PREFIXES)


def _nfkc_shadow(text: str) -> tuple[str, list[tuple[int, int]]]:
  """Normalize combining sequences while retaining their original spans."""
  pieces = []
  spans = []
  start = 0
  for end in range(1, len(text) + 1):
    if end < len(text) and unicodedata.category(text[end]).startswith("M"):
      continue
    piece = unicodedata.normalize("NFKC", text[start:end])
    pieces.append(piece)
    spans.extend((start, end) for _ in piece)
    start = end
  return "".join(pieces), spans


def _numeric_keys(body: str) -> list[str]:
  numbers = []
  for part in re.split(r"\s*,\s*", body):
    range_match = re.fullmatch(r"(\d+)\s*[-\u2013\u2014]\s*(\d+)", part)
    if range_match:
      start, end = map(int, range_match.groups())
      if end < start or end - start > 100:
        continue
      numbers.extend(range(start, end + 1))
    else:
      numbers.append(int(part))
  return [f"number:{number}" for number in numbers]


def _citation_records(text: str) -> list[dict]:
  """Return parsed citation identities and their spans.

  Parenthetical citations require an author/year comma, avoiding prose such
  as `(Data collected in 2020)`. APA page locators are accepted. Narrative
  and numeric citations normalize to the same keys used by claims.json.
  """
  records = []
  for match in _PAREN_RE.finditer(text):
    for part in match.group("body").split(";"):
      parsed = _PAREN_AUTHOR_YEAR_RE.fullmatch(part.strip())
      if not parsed or not _valid_author_label(parsed.group("author")):
        continue
      records.append({
          "key": f"author:{_author_key(parsed.group('author'))}:"
                 f"{parsed.group('year').lower()}",
          "start": match.start(), "end": match.end(),
      })
  narrative_text, narrative_spans = _nfkc_shadow(text)
  narrative_start = 0
  while match := _NARRATIVE_RE.search(narrative_text, narrative_start):
    if not _valid_narrative_author_label(match.group("author")):
      narrative_start = match.start("author") + 1
      continue
    records.append({
        "key": f"author:{_author_key(match.group('author'))}:"
               f"{match.group('year').lower()}",
        "start": narrative_spans[match.start()][0],
        "end": narrative_spans[match.end() - 1][1],
    })
    narrative_start = match.end()
  for match in _NUMERIC_CITATION_RE.finditer(text):
    for key in _numeric_keys(match.group("body")):
      records.append({"key": key, "start": match.start(), "end": match.end()})
  return records


def citation_keys(text: str) -> set[str]:
  """Parse a citation as rendered or as a compact `Author, year` value."""
  records = _citation_records(text)
  if not records and text.strip() and not text.lstrip().startswith("["):
    records = _citation_records(f"({text.strip()})")
  return {record["key"] for record in records}


def _strip_citations(sentence: str, records: list[dict]) -> str:
  spans = [(r["start"], r["end"]) for r in records]
  spans.extend((m.start(), m.end()) for m in _ABSTRACT_TAG_RE.finditer(sentence))
  for start, end in sorted(set(spans), reverse=True):
    sentence = sentence[:start] + sentence[end:]
  return sentence


def _claim_text_matches(claim_norm: str, sent_norm: str) -> bool:
  return bool(
      claim_norm and ((len(claim_norm) >= 30 and claim_norm in sent_norm)
                      or (len(sent_norm) >= 30 and sent_norm in claim_norm)
                      or difflib.SequenceMatcher(
                          None, claim_norm, sent_norm,
                          autojunk=False).ratio()
                      >= _COVERAGE_MATCH_THRESHOLD))


_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|neither|nor|none|without|cannot)\b|n't\b")
_DIRECTION_POLES = {
    **dict.fromkeys(
        "increase increased increases increasing rise rises rose risen rising "
        "higher more greater larger stronger better improve improved improves "
        "improving gain gained gains elevated".split(), "up"),
    **dict.fromkeys(
        "decrease decreased decreases decreasing fall falls fell fallen "
        "falling lower less fewer smaller weaker worse worsen worsened "
        "worsens reduce reduced reduces reducing decline declined declines "
        "declining drop dropped drops loss".split(), "down"),
}


def _polarity(text_norm: str) -> tuple[int, frozenset[str]]:
  poles = frozenset(_DIRECTION_POLES[word]
                    for word in re.findall(r"[a-z]+", text_norm)
                    if word in _DIRECTION_POLES)
  return len(_NEGATION_RE.findall(text_norm)) % 2, poles


_NEGATION_TOKENS = frozenset("no not never neither nor none without".split())


def _token_span(claim_tokens: list[str], sent_tokens: list[str]) -> set[int]:
  return {position
          for lo in range(len(sent_tokens) - len(claim_tokens) + 1)
          if sent_tokens[lo:lo + len(claim_tokens)] == claim_tokens
          for position in range(lo, lo + len(claim_tokens))}


def _claim_windows(claim_tokens: list[str], sent_tokens: list[str],
                   taken: set[int]) -> tuple[float, list[tuple[int, int]]]:
  scored = []
  for length in range(max(1, len(claim_tokens) - 2), len(claim_tokens) + 3):
    for lo in range(max(1, len(sent_tokens) - length + 1)):
      hi = min(lo + length, len(sent_tokens))
      if not taken.intersection(range(lo, hi)):
        scored.append((difflib.SequenceMatcher(
            None, claim_tokens, sent_tokens[lo:hi], autojunk=False).ratio(),
            lo, hi))
  best = max((ratio for ratio, _lo, _hi in scored), default=0.0)
  return best, sorted({(lo, hi) for ratio, lo, hi in scored if ratio == best})


def _negation_count(tokens: list[str]) -> int:
  return sum(token in _NEGATION_TOKENS for token in tokens)


def _window_conflicts(claim_tokens: list[str], sent_tokens: list[str],
                      lo: int, hi: int) -> tuple[set[int], list[bool]]:
  opcodes = difflib.SequenceMatcher(
      None, claim_tokens, sent_tokens[lo:hi], autojunk=False).get_opcodes()
  equal, conflicts = set(), []
  for index, (tag, i1, i2, j1, j2) in enumerate(opcodes):
    if tag == "equal":
      equal.update(range(lo + j1, lo + j2))
    elif (_negation_count(claim_tokens[i1:i2])
          != _negation_count(sent_tokens[lo + j1:lo + j2])):
      conflicts.append(
          i2 - i1 <= 1 and j2 - j1 <= 1 and 0 < index < len(opcodes) - 1
          and opcodes[index - 1][0] == opcodes[index + 1][0] == "equal")
  return equal, conflicts


def _negation_verdict(sent_norm: str, claim_texts: list[str],
                      explained: bool = False) -> str | None:
  sent_tokens = _cue_tokens(sent_norm)
  claims = [_cue_tokens(text) for text in claim_texts]
  owned = [_token_span(claim_tokens, sent_tokens) for claim_tokens in claims]

  def windows_for(index):
    taken = set().union(*owned[:index], *owned[index + 1:])
    ratio, windows = _claim_windows(claims[index], sent_tokens, taken)
    if ratio < _COVERAGE_MATCH_THRESHOLD:
      return []
    return [(set(range(lo, hi)), *_window_conflicts(
        claims[index], sent_tokens, lo, hi)) for lo, hi in windows]

  aligned = set().union(*owned)
  pending = []
  for index in range(len(claims)):
    if owned[index]:
      continue
    results = windows_for(index)
    if results and not any(conflicts for _, _, conflicts in results):
      owned[index] = set.intersection(*(span for span, _, _ in results))
      aligned |= set.intersection(*(equal for _, equal, _ in results))
    elif results:
      pending.append(index)
  verdict = None
  for index in pending:
    results = windows_for(index)
    if not results:
      continue
    aligned |= set.intersection(*(equal for _, equal, _ in results))
    if all(any(conflicts) for _, _, conflicts in results):
      return "critical"
    if any(conflicts for _, _, conflicts in results):
      verdict = "warning"
  if not explained and any(
      token in _NEGATION_TOKENS and position not in aligned
      for position, token in enumerate(sent_tokens)):
    return "warning"
  return verdict


_CERTAINTY_ROOTS = {
    "conclusively": "conclusive", "definitively": "definitive",
    "undoubtedly": "undoubted", "eliminates": "eliminate",
    **dict.fromkeys("prove proves proved proven".split(), "prove"),
    **dict.fromkeys("cure cures cured".split(), "cure"),
    **dict.fromkeys("prevent prevents prevented".split(), "prevent"),
}
_REPORTING_CUES = frozenset("found showed shown demonstrated observed".split())
_LEFTOVER_CUES = frozenset(
    "increase increased increases increasing rise rises rose risen rising "
    "improve improved improves improving gain gained gains decrease "
    "decreased decreases decreasing fell fallen falling worsen "
    "worsened worsens reduce reduced reduces reducing decline declined "
    "declines declining drop dropped drops associated linked caused causes "
    "outperformed predicted effective efficacy".split()) | frozenset(
        _CERTAINTY_ROOTS)
_FINDING_CUES = _LEFTOVER_CUES | _REPORTING_CUES
_EFFECT_WORDS = frozenset(
    "change changes changed effect effects difference differences differ "
    "differed association associations benefit benefits impact "
    "impacts".split())
_HEDGE_MODALS = frozenset({"may", "might", "could"})
_RESULT_INFINITIVES = frozenset(
    "shown found proven known likely able said reported demonstrated "
    "thought believed".split())
_RESEARCH_VERBS = frozenset(
    "determine test examine assess investigate establish clarify".split())
_OPEN_QUESTION_RE = re.compile(
    r"\b(?:remains?|is|are|was) (?:unknown|unclear|untested|uncertain)\b"
    r"|\bhas not been (?:tested|established)\b")
_QUESTION_RE = re.compile(
    r"^(?:do|does|did|can|could|is|are|was|were|will|would|should)\b[^?]*\?$")


def _cue_tokens(text_norm: str) -> list[str]:
  return re.findall(
      r"[a-z]+", text_norm.replace("n't", " not").replace("cannot", "can not"))


def _hedged(tokens: list[str], index: int, text_norm: str) -> bool:
  if _HEDGE_MODALS.intersection(tokens[max(0, index - 2):index]):
    return True
  if (index and tokens[index - 1] == "to"
      and (index < 2 or tokens[index - 2] not in _RESULT_INFINITIVES)):
    return True
  whether = [position for position in range(max(0, index - 6), index)
             if tokens[position] == "whether"]
  if not whether:
    return False
  start = whether[-1]
  return bool(_RESEARCH_VERBS.intersection(tokens[max(0, start - 3):start])
              or _OPEN_QUESTION_RE.search(text_norm))


def _live_cues(tokens: list[str], text_norm: str, vocabulary) -> list[int]:
  if _QUESTION_RE.match(text_norm):
    return []
  return [index for index, token in enumerate(tokens)
          if token in vocabulary and not _hedged(tokens, index, text_norm)]


def _certainty_roots(text_norm: str) -> frozenset[str]:
  tokens = _cue_tokens(text_norm)
  return frozenset(
      _CERTAINTY_ROOTS[tokens[index]]
      for index in _live_cues(tokens, text_norm, _CERTAINTY_ROOTS)
      if not ({"not", "never"}.intersection(tokens[max(0, index - 2):index])
              and "only" not in tokens[max(0, index - 2):index + 3]))


def _states_finding(text_norm: str, cues=_FINDING_CUES) -> bool:
  tokens = _cue_tokens(text_norm)
  return bool(_live_cues(tokens, text_norm, cues)
              or (_NEGATION_RE.search(text_norm)
                  and _live_cues(tokens, text_norm, _EFFECT_WORDS)))


def _leftover_states_finding(sent_norm: str, claim_texts: list[str]) -> bool:
  tokens = _cue_tokens(sent_norm)
  covered = [False] * len(tokens)
  for claim_text in claim_texts:
    matcher = difflib.SequenceMatcher(
        None, _cue_tokens(claim_text), tokens, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
      if tag in ("equal", "replace"):
        covered[j1:j2] = [True] * (j2 - j1)
  return any(
      _states_finding(" ".join(token for token, _ in run), _LEFTOVER_CUES)
      for is_covered, run in itertools.groupby(
          zip(tokens, covered), key=lambda pair: pair[1])
      if not is_covered)


def _wording_gap(sent_norm: str, matching: list[dict]) -> str | None:
  if (all(item["role"] == "background" for item in matching)
      and _states_finding(sent_norm)):
    return "coverage_background_finding"
  if _certainty_roots(sent_norm) - frozenset().union(
      *(_certainty_roots(item["text"]) for item in matching)):
    return "coverage_unsupported_certainty"
  if _leftover_states_finding(sent_norm, [item["text"] for item in matching]):
    return "coverage_leftover_finding"
  return None


_QUANTIFIER_RE = re.compile(
    r"\b(?:more|less|fewer|greater)\s+than\s+[-+]?[\d.,]*\d")


def _polarity_risks(claim_norm: str, quote_norm: str) -> list[str]:
  """Flag a claim whose negation or direction reverses its quote."""
  claim_negated, claim_poles = _polarity(_QUANTIFIER_RE.sub(" ", claim_norm))
  quote_negated, quote_poles = _polarity(_QUANTIFIER_RE.sub(" ", quote_norm))
  risks = []
  if claim_negated != quote_negated:
    risks.append("claim_negation_mismatch")
  if claim_poles and quote_poles and claim_poles.isdisjoint(quote_poles):
    risks.append("claim_direction_mismatch")
  return risks


_HEADING_RE = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*\Z")
_ORDERED_ITEM_RE = re.compile(r"\s{0,3}\d{1,9}[.)]\s+")
_REFERENCE_HEADINGS = frozenset(
    {"references", "reference list", "bibliography", "works cited"})


def _prose_paragraphs(text: str) -> list[str]:
  paragraphs = []
  current = []
  in_list = False
  skip_level = None
  for line in text.splitlines():
    heading = _HEADING_RE.fullmatch(line)
    if heading or not line.strip():
      if current:
        paragraphs.append("\n".join(current))
        current = []
      in_list = False
    if heading:
      level = len(heading.group(1))
      if skip_level is not None and level <= skip_level:
        skip_level = None
      if heading.group(2).strip(" *_:").lower() in _REFERENCE_HEADINGS:
        skip_level = level
      continue
    if line.strip() and skip_level is None:
      item = _ORDERED_ITEM_RE.match(line)
      if item and (in_list or not current):
        in_list = True
        if current:
          paragraphs.append("\n".join(current))
        current = [line[item.end():]]
      else:
        current.append(line)
  if current:
    paragraphs.append("\n".join(current))
  return paragraphs


def _split_sentences(text: str) -> list[str]:
  marker = "\u0000"
  sentences = []
  for paragraph in _prose_paragraphs(text):
    protected = re.sub(
        r"\b(?:et al|pp?|e\.g|i\.e)\.",
        lambda match: match.group().replace(".", marker), paragraph,
        flags=re.IGNORECASE)
    sentences.extend(sentence.replace(marker, ".") for sentence in
                     re.split(r"(?<=[.!?])\s+", protected.strip()))
  return sentences


def coverage_gaps(synthesis: str, claims: list, results: list) -> list[dict]:
  claim_data = []
  for claim, result in zip(claims, results):
    if result.get("status") not in ("verified", "background"):
      continue
    claim_text = claim.get("claim") or ""
    claim_records = _citation_records(claim_text)
    claim_norm = normalize_text(_strip_citations(claim_text, claim_records))
    claim_data.append({
        "text": claim_norm,
        "keys": citation_keys(claim.get("citation") or ""),
        "role": claim.get("role", "evidence"),
        "numbers": collections.Counter(_prose_numbers(claim_norm)),
        "bindings": set(_number_bindings(claim_norm)),
    })
  gaps = []
  for sentence_index, sentence in enumerate(_split_sentences(synthesis)):
    records = _citation_records(sentence)
    sentence_keys = {r["key"] for r in records}
    sent_norm = normalize_text(_strip_citations(sentence, records))
    sentence_numbers = collections.Counter(_prose_numbers(sent_norm))
    if not sentence_keys:
      if sentence_numbers:
        reason = "coverage_number_missing"
      elif _certainty_roots(sent_norm):
        reason = "coverage_uncited_assertion"
      else:
        continue
      gaps.append({
          "sentence": sentence.strip(),
          "synthesis_sentence_index": sentence_index,
          "citation_key": None,
          "reason_code": reason,
      })
      continue
    sent_polarity = _polarity(sent_norm)
    parts = [part.strip(" .!?") for part in re.split(r"\band\b", sent_norm)]
    for key in sorted(sentence_keys):
      keyed = [item for item in claim_data if key in item["keys"]]
      matching = [item for item in keyed
                  if _claim_text_matches(item["text"], sent_norm)
                  and _polarity(item["text"]) == sent_polarity]
      exact = {item["text"].strip(" .!?"): item for item in keyed}
      if len(parts) > 1 and all(len(part) >= 30 and part in exact
                                for part in parts):
        matching += [exact[part] for part in parts
                     if exact[part] not in matching]
      sent_negations = _negation_count(_cue_tokens(sent_norm))
      negation = _negation_verdict(
          sent_norm, [item["text"] for item in keyed],
          any(_negation_count(_cue_tokens(item["text"])) == sent_negations
              for item in matching))
      if negation == "critical":
        reason = "coverage_negation_conflict"
      elif not matching:
        reason = "coverage_identity_missing"
      elif sentence_numbers and any(item["role"] == "background"
                                    for item in matching):
        reason = "coverage_role_invalid"
      else:
        available_numbers = collections.Counter()
        for item in matching:
          for number, count in item["numbers"].items():
            available_numbers[number] = max(
                available_numbers[number], count)
        bindings = set().union(*(item["bindings"] for item in matching))
        if (sentence_numbers - available_numbers
            or _misbound_numbers(sent_norm, bindings)):
          reason = "coverage_number_missing"
        else:
          reason = _wording_gap(sent_norm, matching) or (
              "coverage_negation_unaligned" if negation else None)
          if reason is None:
            continue
      gaps.append({
          "sentence": sentence.strip(),
          "synthesis_sentence_index": sentence_index,
          "citation_key": key,
          "reason_code": reason,
      })
  return gaps


def _validate_entries_value(entries) -> None:
  if not isinstance(entries, list) or not entries:
    raise ValueError("claims.json must be a non-empty JSON array of objects")
  for index, entry in enumerate(entries):
    if not isinstance(entry, dict):
      raise ValueError(f"claims.json entry {index} must be an object")
    role = entry.get("role", "evidence")
    if role not in ("evidence", "background"):
      raise ValueError(
          f"claims.json entry {index} has invalid role {role!r}")
    required = ("claim", "paper_id", "citation", "supporting_quote")
    for field in required:
      if not isinstance(entry.get(field), str) or not entry[field].strip():
        raise ValueError(
            f"claims.json entry {index} requires non-empty {field!r}")


def validate_entries(entries) -> None:
  try:
    _validate_entries_value(entries)
  except ValueError as exc:
    sys.exit(str(exc))


def _invalid_binding(entry: dict, reason_code: str) -> dict:
  return {"claim": entry.get("claim"), "paper_id": entry.get("paper_id"),
          "citation": entry.get("citation"),
          "supporting_quote": entry.get("supporting_quote"),
          "status": "invalid_binding", "reason_code": reason_code,
          "source_scope": None, "quote_match_ratio": None,
          "matched": None, "best_window": None, "quote_is_title": False,
          "context_risks": [], "anchors": None}


def _validate_citation_bindings(
    entries: list[dict], records: list[dict] | CorpusIndex,
    references: list | None,
) -> list[dict | None]:
  """Bind every declared citation to passed trusted metadata."""
  corpus = _index_corpus(records)
  records = corpus.records
  numeric = _numeric_reference_map_from_items(references, records)
  results = []
  for index, entry in enumerate(entries):
    keys = citation_keys(entry["citation"])
    if len(keys) != 1:
      results.append(_invalid_binding(entry, "citation_unparseable"))
      continue
    paper_matches = corpus.matches(entry["paper_id"])
    if len(paper_matches) > 1:
      results.append(_invalid_binding(entry, "paper_ambiguous")); continue
    if not paper_matches:
      results.append(_invalid_binding(entry, "paper_not_in_corpus")); continue
    record = paper_matches[0]
    trusted_role = record.get("role")
    declared_role = entry.get("role", "evidence")
    if trusted_role not in ("evidence", "background"):
      results.append(_invalid_binding(entry, "corpus_metadata_missing")); continue
    if declared_role != trusted_role:
      results.append(_invalid_binding(entry, "role_mismatch")); continue
    key = next(iter(citation_keys(entry["citation"])))
    if key.startswith("author:"):
      if not record.get("authors"):
        results.append(_invalid_binding(entry, "corpus_metadata_missing")); continue
      if not _author_year_binding_matches(key, record):
        results.append(_invalid_binding(entry, "citation_identity_mismatch")); continue
      if _author_year_is_ambiguous(key, records):
        results.append(_invalid_binding(entry, "citation_ambiguous")); continue
    elif key not in numeric or numeric.get(key) is None:
      results.append(_invalid_binding(entry, "reference_not_found")); continue
    elif "_binding_error" in numeric[key]:
      results.append(_invalid_binding(entry, numeric[key]["_binding_error"])); continue
    elif numeric[key].get("key") != record.get("key"):
      results.append(_invalid_binding(entry, "citation_identity_mismatch")); continue
    results.append(None)
  return results


def validate_citation_bindings(entries: list[dict], workspace,
                               references: str | None = None) -> list[dict | None]:
  """Legacy path-loading wrapper around the shared binding algorithm."""
  records = _corpus_records(workspace)
  items = None if references is None else _read_json(
      pathlib.Path(references), "references")
  try:
    return _validate_citation_bindings(entries, records, items)
  except ValueError as exc:
    sys.exit(str(exc))


def _source_scope(paper_id: str, records: CorpusIndex) -> str:
  record = _record_for_paper_id(records, paper_id)
  if record is None:
    raise ValueError("source scope requires a unique trusted corpus record")
  marker = record.get("fulltext")
  if marker in ("abstract", "abstract-only"):
    return "abstract"
  if marker == "fulltext":
    return "fulltext"
  raise ValueError(
      "corpus fulltext metadata must identify fulltext or abstract-only scope")


def _check_entry_from_source_texts(
    entry: dict, records: CorpusIndex, source_texts: dict[str, str],
) -> dict:
  paper_id = entry.get("paper_id") or ""
  raw = source_texts.get(sanitize_id(paper_id))
  loaded = None if raw is None else (
      raw, normalize_text(raw), _source_scope(paper_id, records))
  return _check_entry_loaded(entry, loaded)


def corpus_with_source_scopes(
    records: list[dict], source_scopes: dict[str, str],
) -> list[dict]:
  """Copy corpus records with loader-observed source scope made explicit."""
  return CorpusIndex(records).with_source_scopes(source_scopes).records


_REGISTRY_IDS = ("doi", "pmid", "pmcid", "arxiv")


def _cited_records(
    entries: list[dict], corpus_records: list[dict] | CorpusIndex,
):
  corpus = _index_corpus(corpus_records)
  seen = set()
  for entry in entries:
    paper_id = entry.get("paper_id") if isinstance(entry, dict) else None
    if not isinstance(paper_id, str) or paper_id in seen:
      continue
    seen.add(paper_id)
    record = _record_for_paper_id(corpus, paper_id)
    if record is not None:
      yield paper_id, record


def unlisted_cited_papers(
    entries: list[dict], corpus_records: list[dict] | CorpusIndex,
    references: list,
) -> list[str]:
  """Paper ids whose corpus record no bibliography entry identifies."""
  if not isinstance(references, list):
    raise ValueError("references JSON must be an ordered array")
  corpus = _index_corpus(corpus_records)
  listed_ids = {id(record) for item in references
                if (record := _reference_record(item, corpus.records)[0])}
  return [paper_id for paper_id, record in _cited_records(
              entries, corpus)
          if id(record) not in listed_ids]


def unregistered_cited_papers(
    entries: list[dict], corpus_records: list[dict] | CorpusIndex,
) -> list[str]:
  """Paper ids whose corpus record carries no DOI, PMID, PMCID or arXiv id."""
  return [paper_id for paper_id, record in _cited_records(
              entries, corpus_records)
          if not any((record.get("ids") or {}).get(name)
                     for name in _REGISTRY_IDS)]


_LIBRARY_SOURCES = frozenset({"zotero", "bibtex", "csl", "pdf_folder"})


def _unregistered_library_record(record: dict) -> bool:
  sources = set(str(record.get("found_via") or "").split("+"))
  return bool(_LIBRARY_SOURCES & sources) and not any(
      (record.get("ids") or {}).get(name) for name in _REGISTRY_IDS)


def library_unregistered_references(
    references, corpus_records: list[dict] | CorpusIndex, user_pdf_dirs: set[str],
) -> set[int]:
  """Refs indexes whose title is exactly a library record no registry identifies."""
  if not isinstance(references, list) or not user_pdf_dirs:
    return set()
  corpus = _index_corpus(corpus_records)
  candidates = {id(record) for directory in user_pdf_dirs
                if (record := _record_for_paper_id(corpus, directory))
                and _unregistered_library_record(record)}
  indexes = set()
  for index, item in enumerate(references if candidates else ()):
    cited = item.get("title") if isinstance(item, dict) else item
    if not isinstance(cited, str):
      continue
    record, _ = _reference_record(item, corpus.records)
    if (record is not None and id(record) in candidates
        and _normalized_tokens(cited) == _normalized_tokens(
            record.get("title") or "")):
      indexes.add(index)
  return indexes


_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)")


def doi_key(doi) -> str:
  return _DOI_PREFIX_RE.sub("", str(doi).strip().lower())


def unconfirmed_doi_papers(
    entries: list[dict], corpus_records: list[dict] | CorpusIndex,
    confirmed: set[str],
) -> list[tuple[str, str]]:
  """(paper id, DOI) for each cited record whose DOI is not in `confirmed`."""
  return [(paper_id, doi) for paper_id, record in _cited_records(
              entries, corpus_records)
          if (doi := (record.get("ids") or {}).get("doi"))
          and doi_key(doi) not in confirmed]


def check_claims_document(
    entries: list[dict], corpus_records: list[dict] | CorpusIndex,
    source_texts: dict[str, str], synthesis: str | None, references: list | None,
) -> dict:
  """Validate claims using only explicitly supplied immutable values."""
  _validate_entries_value(entries)
  corpus = _index_corpus(corpus_records)
  if not isinstance(corpus.records, list) or not all(
      isinstance(record, dict) for record in corpus.records):
    raise ValueError("corpus.json must be a JSON array of objects")
  if not isinstance(source_texts, dict) or not all(
      isinstance(key, str) and isinstance(value, str)
      for key, value in source_texts.items()):
    raise ValueError("source_texts must map paper identifiers to text")
  bindings = _validate_citation_bindings(
      entries, corpus, references)
  results = [
      binding if binding is not None else _check_entry_from_source_texts(
          entry, corpus, source_texts)
      for entry, binding in zip(entries, bindings)
  ]

  coverage_checked = synthesis is not None
  if coverage_checked:
    if not isinstance(synthesis, str) or not synthesis.strip():
      raise ValueError("synthesis file must not be empty")
    if not _citation_records(synthesis):
      raise ValueError(
          "synthesis file contains no supported citation identities")
    for gap in coverage_gaps(synthesis, entries, results):
      results.append({"claim": gap["sentence"], "paper_id": None,
                      "citation": gap["citation_key"],
                      "synthesis_sentence_index":
                          gap["synthesis_sentence_index"],
                      "supporting_quote": None, "status": "uncovered_claim",
                      "reason_code": gap["reason_code"],
                      "source_scope": None, "quote_match_ratio": None,
                      "matched": None, "best_window": None,
                      "quote_is_title": False, "context_risks": [],
                      "anchors": None})

  tally = collections.Counter(result["status"] for result in results)
  counts = {status: tally[status] for status in
            ("verified", "needs_review", "background", "fabricated_quote",
             "uncovered_claim", "source_missing", "no_quote",
             "quote_too_short", "invalid_binding")}
  return {"total": len(results), **counts,
          "coverage_checked": coverage_checked, "results": results}


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(
      description="Verify claims' supporting quotes against cited sources.")
  parser.add_argument("--claims", required=True)
  parser.add_argument("--workspace", required=True)
  parser.add_argument("--synthesis")
  parser.add_argument("--references",
                      help="Ordered refs.json; required for numeric citations")
  args = parser.parse_args(argv)

  try:
    entries = json.loads(pathlib.Path(args.claims).read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as err:
    sys.exit(f"Cannot read claims file {args.claims}: {err}")
  validate_entries(entries)
  corpus_records = _corpus_records(args.workspace)
  references = None
  if args.references is not None:
    references = _read_json(pathlib.Path(args.references), "references")
  source_texts = {}
  source_scopes = {}
  for entry in entries:
    paper_id = entry.get("paper_id") or ""
    safe_id = sanitize_id(paper_id)
    if safe_id in source_texts:
      continue
    loaded = load_source(pathlib.Path(args.workspace), paper_id)
    if loaded is not None:
      source_texts[safe_id] = loaded[0]
      source_scopes[safe_id] = loaded[1]
  corpus = CorpusIndex(corpus_records).with_source_scopes(source_scopes)

  synthesis = None
  if args.synthesis is not None:
    try:
      synthesis = pathlib.Path(args.synthesis).read_text(encoding="utf-8")
    except OSError as err:
      sys.exit(f"Cannot read synthesis file {args.synthesis}: {err}")
  try:
    report = check_claims_document(
        entries, corpus, source_texts, synthesis, references)
  except ValueError as exc:
    sys.exit(str(exc))

  results = report["results"]
  coverage_checked = report["coverage_checked"]
  counts = {status: report[status] for status in
            ("verified", "needs_review", "background", "fabricated_quote",
             "uncovered_claim", "source_missing", "no_quote",
             "quote_too_short", "invalid_binding")}
  abstract_verified = sum(1 for r in results if r["status"] == "verified"
                          and r["source_scope"] == "abstract")
  print(json.dumps(report, indent=2))
  unresolved = (counts["source_missing"] + counts["no_quote"]
                + counts["quote_too_short"])
  summary = (f"Claims: {counts['verified']} verified, "
             f"{counts['needs_review']} needs review, "
             f"{counts['background']} background, "
             f"{counts['fabricated_quote']} fabricated, "
             f"{counts['uncovered_claim']} uncovered (of {len(results)}); "
             f"{abstract_verified} verified only against an abstract")
  if unresolved:
    summary += f"; {unresolved} unresolved source/quote errors"
  print(summary, file=sys.stderr)
  return 1 if any(counts[s] for s in _HARD_FAILS) else 0


if __name__ == "__main__":
  sys.exit(main())
