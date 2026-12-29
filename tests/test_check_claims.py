# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pytest",
# ]
# ///

import importlib.util
import json
import pathlib
import sys
import time

import pytest

_SCRIPTS = (pathlib.Path(__file__).resolve().parent.parent
            / "skills/literature-review/scripts")
sys.path.insert(0, str(_SCRIPTS))
_SCRIPT = _SCRIPTS / "check_claims.py"
_spec = importlib.util.spec_from_file_location("check_claims", _SCRIPT)
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

_SOURCE = (
    "We enrolled 814 adult patients across 12 regional hospitals. "
    "Thirty-day readmissions fell 18% in the treatment arm relative to "
    "usual care, a difference that persisted after adjustment. Mortality "
    "did not differ between groups at 90 days. Adherence averaged 71% "
    "and declined over the follow-up period.")


def _ws(tmp_path, papers):
  for pid, files in papers.items():
    d = tmp_path / "papers" / pid
    d.mkdir(parents=True)
    for name, text in files.items():
      (d / name).write_text(text, encoding="utf-8")
  return tmp_path


def _entry(claim="Readmissions fell 18% in the treatment arm of the trial.",
           paper_id="p1",
           citation="Patel, 2022",
           quote="Thirty-day readmissions fell 18% in the treatment arm "
                 "relative to usual care",
           **kw):
  return {"claim": claim, "paper_id": paper_id,
          "citation": citation, "supporting_quote": quote, **kw}


# --- normalize_text ---

def test_normalize_collapses_whitespace_and_case():
  assert cc.normalize_text("The  Treatment\n ARM") == "the treatment arm"


def test_normalize_dehyphenates_linebreak_artifacts():
  assert "readmission" in cc.normalize_text("read-\nmission rates")


def test_normalize_maps_ligatures_and_curly_quotes():
  assert cc.normalize_text("ﬁndings “matter”") == (
      'findings "matter"')


def test_normalize_strips_soft_hyphens_and_dashes():
  assert cc.normalize_text("state­of—the–art") == (
      "stateof-the-art")


# --- find_quote ---

def test_find_quote_exact_after_normalization():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text("Mortality did not differ between groups at 90 days.")
  r = cc.find_quote(q, src)
  assert r["method"] == "exact" and r["coverage"] == 1.0


def test_find_quote_fuzzy_survives_noise():
  noisy = cc.normalize_text(
      _SOURCE.replace("treatment arm", "treat-\nment arm")
             .replace("fell", "feﬂl" if False else "fell"))
  q = cc.normalize_text("readmissions fell 18% in the treatment arm "
                        "relative to usual care")
  r = cc.find_quote(q, noisy)
  assert r["coverage"] >= cc._QUOTE_MATCH_THRESHOLD


def test_find_quote_rejects_heavy_rewrite():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text("hospital returns dropped by nearly a fifth for "
                        "exercised patients in this cohort")
  r = cc.find_quote(q, src)
  assert r["coverage"] < cc._QUOTE_MATCH_THRESHOLD


def test_find_quote_reports_best_window_on_failure():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text("we surveyed 814 nurses across twelve county clinics "
                        "during the enrollment window")
  r = cc.find_quote(q, src)
  assert r["coverage"] < cc._QUOTE_MATCH_THRESHOLD
  assert r["window"]


def test_find_quote_per_sentence_fallback_spans_artifact():
  broken = _SOURCE.replace(
      "usual care, a difference that persisted after adjustment. Mortality",
      "usual care. RUNNING HEADER PAGE 7. Mortality")
  src = cc.normalize_text(broken)
  q = cc.normalize_text(
      "Thirty-day readmissions fell 18% in the treatment arm relative to "
      "usual care. Mortality did not differ between groups at 90 days.")
  r = cc.find_quote(q, src)
  assert r["method"] in ("per_sentence", "fuzzy", "exact")
  assert r["coverage"] >= cc._QUOTE_MATCH_THRESHOLD


def test_find_quote_per_sentence_reports_matching_window():
  src = cc.normalize_text(_SOURCE.replace(
      "usual care, a difference that persisted after adjustment. Mortality",
      "usual care. RUNNING HEADER PAGE 7. Mortality"))
  q = cc.normalize_text(
      "Thirty-day readmissions fell 18% in the treatment arm relative to "
      "usual care. Mortality did not differ between groups at 90 days.")
  r = cc.find_quote(q, src)
  if r["method"] == "per_sentence":
    assert "mortality" in r["window"] or "readmissions" in r["window"]


def test_find_quote_no_fallback_when_a_sentence_is_tiny():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text(
      "It fell. Completely invented assertion about nurse staffing ratios "
      "across regional county clinics in the third quarter.")
  r = cc.find_quote(q, src)
  assert r["method"] is None


def test_find_quote_rejects_swapped_number():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text("Thirty-day readmissions fell 28% in the treatment "
                        "arm relative to usual care")
  assert cc.find_quote(q, src)["method"] is None


def test_find_quote_accepts_genuine_number_in_quote():
  src = cc.normalize_text(_SOURCE)
  q = cc.normalize_text("Thirty-day readmissions fell 18% in the treatment "
                        "arm relative to usual care")
  assert cc.find_quote(q, src)["method"] is not None


def test_find_quote_rejects_deleted_negation():
  src = cc.normalize_text(
      "Mortality did not differ between groups at 90 days in the cohort.")
  q = cc.normalize_text(
      "Mortality did differ between groups at 90 days in the cohort.")
  assert cc.find_quote(q, src)["method"] is None


def test_find_quote_rejects_deleted_percent_sign():
  src = cc.normalize_text(
      "The rate was 18% among treated patients across the entire cohort.")
  q = cc.normalize_text(
      "The rate was 18 among treated patients across the entire cohort.")
  assert cc.find_quote(q, src)["method"] is None


def test_find_quote_rejects_word_substitution():
  src = cc.normalize_text(
      "We enrolled 814 adult patients across 12 regional hospitals.")
  q = cc.normalize_text(
      "We enrolled 814 adult weights across 12 regional hospitals.")
  assert cc.find_quote(q, src)["method"] is None


@pytest.mark.parametrize(("source", "quote"), [
    ("The café intervention reduced admissions across the cohort.",
     "The cafè intervention reduced admissions across the cohort."),
    ("Вмешательство снизило смертность среди участников исследования.",
     "Вмешательство повысило смертность среди участников исследования."),
])
def test_find_quote_rejects_unicode_alphanumeric_edits(source, quote):
  result = cc.find_quote(cc.normalize_text(quote), cc.normalize_text(source))
  assert result["method"] is None


def test_find_quote_rejects_substantive_pipe_gap():
  source = cc.normalize_text(
      "Readmissions fell across the treatment cohort. "
      "| treatment caused severe adverse events | "
      "Mortality remained unchanged during follow-up.")
  quote = cc.normalize_text(
      "Readmissions fell across the treatment cohort. "
      "Mortality remained unchanged during follow-up.")
  assert cc.find_quote(quote, source)["method"] is None


def test_per_sentence_match_cannot_reuse_one_source_span():
  sentence = "Readmissions fell across the treatment cohort at follow-up."
  source = cc.normalize_text(sentence)
  quote = cc.normalize_text(f"{sentence} {sentence}")
  assert cc.find_quote(quote, source)["method"] is None


def test_find_quote_perf_budget():
  src = cc.normalize_text(("filler sentence about methodology and cohorts. "
                           * 2000) + _SOURCE)
  assert len(src) > 80_000
  q = cc.normalize_text("adherence averaged 71% and declined over the "
                        "follow-up period")
  t0 = time.monotonic()
  for _ in range(40):
    cc.find_quote(q, src)
  assert time.monotonic() - t0 < 30


# --- anchors ---

def test_numbers_grounded_ignores_unaligned_neighbor(tmp_path):
  source = cc.normalize_text(
      "Readmissions fell 18% in the treatment arm here. "
      "Table 2 then lists 28 baseline covariates for the cohort.")
  q = cc.normalize_text(
      "Readmissions fell 28% in the treatment arm here")
  assert cc.find_quote(q, source)["method"] is None


def test_numbers_grounded_rejects_digit_subset_of_larger_number():
  source = cc.normalize_text(
      "We observed a rate of 108 percent decline across cohort members here.")
  q = cc.normalize_text(
      "We observed a rate of 18 percent decline across cohort members here")
  assert cc.find_quote(q, source)["method"] is None


def test_numbers_grounded_rejects_leading_digit_in_source():
  source = cc.normalize_text(
      "We saw 118 percent across the enrolled cohort here today.")
  q = cc.normalize_text(
      "We saw 18 percent across the enrolled cohort here today")
  assert cc.find_quote(q, source)["method"] is None


def test_numbers_grounded_rejects_trailing_digit_in_source():
  source = cc.normalize_text(
      "The rate was 181 percent across the enrolled cohort now here.")
  q = cc.normalize_text(
      "The rate was 18 percent across the enrolled cohort now here")
  assert cc.find_quote(q, source)["method"] is None


def test_numbers_grounded_rejects_fractional_part_of_source_decimal():
  source = cc.normalize_text(
      "The score was 12.5 points across the whole study cohort today.")
  q = cc.normalize_text(
      "The score was 2.5 points across the whole study cohort today")
  assert cc.find_quote(q, source)["method"] is None


def test_numbers_grounded_accepts_genuine_decimal():
  source = cc.normalize_text(
      "The model reached 96.5% sensitivity across the abstract set here.")
  q = cc.normalize_text(
      "The model reached 96.5% sensitivity across the abstract set here")
  assert cc.find_quote(q, source)["method"] is not None


def test_exact_path_rejects_number_substring_of_source():
  src = cc.normalize_text(
      "The team reported 118 percent improvement in the treated arm here now.")
  q = cc.normalize_text(
      "18 percent improvement in the treated arm here now")
  assert q in src
  assert cc.find_quote(q, src)["method"] is None


def test_grounding_rejects_sign_flip():
  src = cc.normalize_text(
      "The correlation was -18 across the full study cohort measured here now.")
  q = cc.normalize_text(
      "The correlation was 18 across the full study cohort measured here now")
  assert cc.find_quote(q, src)["method"] is None


def test_grounding_accepts_matching_sign():
  src = cc.normalize_text(
      "The correlation was -18 across the full study cohort measured here now.")
  q = cc.normalize_text(
      "The correlation was -18 across the full study cohort measured here now")
  assert cc.find_quote(q, src)["method"] is not None


def test_grounding_rejects_leading_decimal_mismatch():
  src = cc.normalize_text(
      "The effect size was .5 across the full study cohort measured today here.")
  q = cc.normalize_text(
      "The effect size was 5 across the full study cohort measured today here")
  assert cc.find_quote(q, src)["method"] is None


def test_numbers_grounded_accepts_number_next_to_noise(tmp_path):
  source = cc.normalize_text(
      "We observed a rate of 18 % decline across cohort members here today.")
  q = cc.normalize_text(
      "We observed a rate of 18% decline across cohort members here today")
  assert cc.find_quote(q, source)["method"] is not None


def test_per_sentence_rejects_distant_stitched_sentences():
  source = cc.normalize_text(
      "The cohort enrolled many adult patients across regional sites here. "
      + ("intervening filler sentence about methodology and design work. " * 25)
      + "Mortality did not differ between the two study groups at follow up.")
  q = cc.normalize_text(
      "The cohort enrolled many adult patients across regional sites here. "
      "Mortality did not differ between the two study groups at follow up.")
  assert cc.find_quote(q, source)["method"] is None


def test_per_sentence_rejects_nearby_substantive_omission():
  source = cc.normalize_text(
      "Readmissions fell across the enrolled treatment cohort at follow up. "
      "The apparent difference disappeared after covariate adjustment. "
      "Mortality did not differ between the two study groups at follow up.")
  q = cc.normalize_text(
      "Readmissions fell across the enrolled treatment cohort at follow up. "
      "Mortality did not differ between the two study groups at follow up.")
  assert cc.find_quote(q, source)["method"] is None


def test_artifact_marker_cannot_hide_substantive_negation():
  source = cc.normalize_text(
      "The intervention journal did not reduce mortality across the cohort.")
  q = cc.normalize_text(
      "The intervention reduce mortality across the cohort")
  assert cc.find_quote(q, source)["method"] is None


def test_lowercase_et_al_prose_is_not_a_structured_artifact_gap():
  assert not cc._is_structured_artifact_gap(
      "readmissions dropped sharply et al. 2020")


def test_author_year_running_header_is_accepted():
  source = cc.normalize_text(
      "The intervention reduced hos Smith et al. 2026 pital readmissions "
      "among adult patients across all regional sites.")
  q = cc.normalize_text(
      "The intervention reduced hospital readmissions among adult patients "
      "across all regional sites.")
  assert cc.find_quote(q, source)["method"] == "fuzzy"


@pytest.mark.parametrize("gap", ["18", "18 of 20"])
def test_bare_numeric_gap_is_never_a_structured_artifact(gap):
  assert not cc._is_structured_artifact_gap(gap)


@pytest.mark.parametrize("gap", ["page 18", "p. 18", "page 18 of 20"])
def test_explicit_page_gap_is_a_structured_artifact(gap):
  assert cc._is_structured_artifact_gap(gap)


@pytest.mark.parametrize(("source", "quote"), [
    ("The study enrolled 18 participants across all regional hospitals "
     "during the prospective observation period.",
     "The study enrolled participants across all regional hospitals during "
     "the prospective observation period."),
    ("The intervention reached 18 percent of eligible adults across all "
     "regional centers during follow-up.",
     "The intervention reached percent of eligible adults across all regional "
     "centers during follow-up."),
    ("The program included 18 hospitals across the regional health system "
     "during the prospective study period.",
     "The program included hospitals across the regional health system during "
     "the prospective study period."),
])
def test_find_quote_rejects_omitted_quantitative_gap(source, quote):
  assert cc.find_quote(
      cc.normalize_text(quote), cc.normalize_text(source))["method"] is None


def test_extract_numbers_keeps_stats_and_substantive_years():
  nums = cc.extract_numbers("In 2022, 814 patients showed an 18% drop "
                            "(p<0.01)")
  assert "814" in nums and "18" in nums and "0.01" in nums
  assert "2022" in nums


def test_extract_numbers_keeps_four_digit_counts():
  assert cc.extract_numbers("The trial enrolled 2020 participants.") == [
      "2020"]


def test_extract_numbers_keeps_year_and_count_in_one_sentence():
  assert cc.extract_numbers(
      "In 2020, the trial enrolled 2019 participants.") == ["2020", "2019"]


@pytest.mark.parametrize("text", [
    "N = 2020, participants completed follow-up.",
    "The 2020 study participants completed follow-up.",
    "Scores increased by 2020 units during follow-up.",
    "Enrollment was around 2020.",
    "The study analyzed around 2020 participants.",
    "Scores ranged from 2019 to 2020.",
    "Scores: from 2019 to 2020.",
    "Scores ranged 2019–2020.",
    "Scores ranged 2019-2020.",
    "2019–2020 participants completed follow-up.",
    "Enrollment ranged between 2019 and 2020 participants.",
])
def test_extract_numbers_grounds_ambiguous_four_digit_values(text):
  assert "2020" in cc.extract_numbers(text)


@pytest.mark.parametrize(("text", "expected"), [
    ("In 2020, the study began recruitment.", ["2020"]),
    ("The study began during 2020.", ["2020"]),
    ("The study ran from 2019 to 2020.", ["2019", "2020"]),
    ("From 2019 to 2020, the study collected outcomes.", ["2019", "2020"]),
    ("Between 2019 and 2020, the study collected outcomes.", ["2019", "2020"]),
    ("The trial was conducted between 2019 and 2020.", ["2019", "2020"]),
    ("The year 2020 marked the start of recruitment.", ["2020"]),
    ("Around 2020, the study began recruitment.", ["2020"]),
    ("The study began around 2020.", ["2020"]),
    ("The study ran 2019–2020.", ["2019", "2020"]),
])
def test_extract_numbers_keeps_every_temporal_construction(text, expected):
  assert cc.extract_numbers(text) == expected


def test_extract_numbers_separates_temporal_and_quantitative_same_value():
  assert cc.extract_numbers(
      "In 2020, enrollment increased by 2020 participants.") == [
          "2020", "2020"]


def test_extract_numbers_keeps_coordinated_temporal_years():
  assert cc.extract_numbers(
      "The study began in 2020 and ended in 2021.") == ["2020", "2021"]
  assert cc.extract_numbers(
      "The study began in 2020 and it ended in 2021.") == ["2020", "2021"]


def test_extract_words_drops_stoplist_and_filler():
  words = cc.extract_words("The study results suggest readmission rates "
                           "declined")
  assert "readmission" in words
  assert "study" not in words and "results" not in words


# --- sanitize + load_source ---

def test_sanitize_id_matches_read_paper_behavior():
  assert cc.sanitize_id("10.1/patel2022") == "10.1_patel2022"
  assert cc.sanitize_id("..evil") == "_evil"
  assert cc.sanitize_id("a b:c") == "a_b_c"
  assert cc.sanitize_id("") == "_"


def test_load_source_prefers_fulltext_then_abstract(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": "full", "abstract.md": "abs"},
                      "p2": {"abstract.md": "abs only"}})
  assert cc.load_source(ws, "p1") == ("full", "fulltext")
  assert cc.load_source(ws, "p2") == ("abs only", "abstract")
  assert cc.load_source(ws, "nope") is None


def test_load_source_rejects_traversal(tmp_path):
  outside = tmp_path / "secret.md"
  outside.write_text("secret")
  ws = _ws(tmp_path / "w", {"p1": {"fulltext.md": "x"}})
  assert cc.load_source(ws, "../secret.md") is None
  assert cc.load_source(ws, "..") is None


# --- check_entry verdicts ---

def test_verified_when_quote_real_and_numbers_present(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(), ws)
  assert r["status"] == "verified"
  assert r["source_scope"] == "fulltext"
  assert "18" in r["anchors"]["numbers_found"]


def test_needs_review_when_claim_has_unanchored_number(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(
      claim="The trial enrolled 814 patients and reduced readmissions by 22%.",
      quote="We enrolled 814 adult patients across 12 regional hospitals."),
      ws)
  assert r["status"] == "needs_review"
  assert "814" in r["anchors"]["numbers_found"]
  assert "22" in r["anchors"]["numbers_missing"]


def test_needs_review_when_four_digit_count_is_unanchored(tmp_path):
  source = ("In 2020, the trial enrolled participants from regional clinics "
            "during a prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim="In 2020, the trial enrolled 2019 participants from clinics.",
      quote=source), ws)
  assert r["status"] == "needs_review"
  assert r["anchors"]["numbers_missing"] == ["2019"]


def test_narrative_year_requires_numeric_anchor(tmp_path):
  source = ("The trial enrolled participants from regional clinics during a "
            "prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim="In 2020, the trial enrolled participants from regional clinics.",
      quote=source), ws)
  assert r["status"] == "needs_review"
  assert r["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_removes_citation_year_before_grounding(tmp_path):
  source = ("In 2020, the trial enrolled 2019 participants from regional clinics "
            "during a prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim=("In 2020, the trial enrolled 2019 participants from regional "
             "clinics (Patel, 2022)."),
      quote=source), ws)
  assert r["status"] == "verified"
  assert r["anchors"]["numbers_found"] == ["2020", "2019"]


@pytest.mark.parametrize("claim", [
    "N = 2020, participants enrolled from regional clinics.",
    "The 2020 study participants enrolled from regional clinics.",
    "Enrollment increased by 2020 units across regional clinics.",
])
def test_claim_anchor_requires_ambiguous_four_digit_values(tmp_path, claim):
  source = ("Participants enrolled from regional clinics during a prospective "
            "observation period with complete follow-up.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(claim=claim, quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_requires_approximate_four_digit_quantity(tmp_path):
  source = ("Participants enrolled from regional clinics during a prospective "
            "observation period with complete follow-up.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim="Enrollment was around 2020.", quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_requires_approximate_count_after_study_predicate(
    tmp_path,
):
  source = ("Participants completed follow-up at regional clinics during a "
            "prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim="The study analyzed around 2020 participants.", quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_requires_clause_opening_dashed_counts(tmp_path):
  source = ("Participants completed follow-up at regional clinics during a "
            "prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim="2019–2020 participants completed follow-up.", quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == ["2019", "2020"]


def test_claim_anchor_consumes_repeated_number_occurrences(tmp_path):
  source = ("In 2020, participants enrolled from regional clinics during a "
            "prospective observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim=("In 2020, the trial enrolled 2020 participants from regional "
             "clinics."), quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_found"] == ["2020"]
  assert result["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_does_not_use_quote_citation_year(tmp_path):
  source = ("Participants enrolled from regional clinics during the planned "
            "observation period (Lee, 2020).")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim="In 2020, participants enrolled from regional clinics.",
      quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == ["2020"]


def test_claim_anchor_grounds_coordinated_temporal_years(tmp_path):
  source = ("The study began in 2020 and ended in 2021 at regional clinics "
            "after the planned observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(
      claim="The study began in 2020 and ended in 2021.", quote=source), ws)
  assert result["status"] == "verified"
  assert result["anchors"]["numbers_missing"] == []
  assert result["anchors"]["numbers_found"] == ["2020", "2021"]


@pytest.mark.parametrize(("claim", "missing"), [
    ("The study ran 2019–2020.", ["2019", "2020"]),
    ("The study began around 2020.", ["2020"]),
    ("The study began in 2020 and it ended in 2021.", ["2020", "2021"]),
])
def test_claim_anchor_requires_normalized_temporal_variants(
    tmp_path, claim, missing,
):
  source = ("The study began recruitment and ended recruitment at regional "
            "clinics after the planned observation period.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  result = cc.check_entry(_entry(claim=claim, quote=source), ws)
  assert result["status"] == "needs_review"
  assert result["anchors"]["numbers_missing"] == missing


def test_fabricated_quote_hard_fails(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(
      quote="we surveyed 814 nurses across twelve county clinics during "
            "the second enrollment window"), ws)
  assert r["status"] == "fabricated_quote"
  assert r["best_window"]


def test_no_quote_and_too_short_hard_fail(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  assert cc.check_entry(_entry(quote=""), ws)["status"] == "no_quote"
  assert cc.check_entry(_entry(quote="the treatment arm"),
                        ws)["status"] == "quote_too_short"


def test_needs_review_when_claim_numbers_absent_from_quote(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(
      claim="Readmissions dropped 42% among 300 enrolled veterans.",
      quote="Mortality did not differ between groups at 90 days. Adherence "
            "averaged 71% and declined over the follow-up period."), ws)
  assert r["status"] == "needs_review"
  assert "42" in r["anchors"]["numbers_missing"]


def test_number_free_claim_with_real_quote_is_verified(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(
      claim="Adherence to the program declined over the follow-up period.",
      quote="Adherence averaged 71% and declined over the follow-up period"),
      ws)
  assert r["status"] == "verified"


def test_boundary_negation_is_needs_review(tmp_path):
  source = ("The intervention did not reduce mortality among adults across "
            "the full follow-up period in this regional cohort.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim="The intervention reduced mortality among adults.",
      quote="reduce mortality among adults across the full follow-up period "
            "in this regional cohort"), ws)
  assert r["status"] == "needs_review"
  assert r["context_risks"] == ["leading_negation_context"]


_RECALL = ("The program found no change in recall after four guided "
           "sessions among adult learners at two regional campuses.")
_READMISSIONS = ("Readmissions increased after the program across all twelve "
                 "regional hospitals in the first year of follow-up.")


@pytest.mark.parametrize("source, claim, risk", [
    (_RECALL, "The program found a change in recall.",
     "claim_negation_mismatch"),
    (_READMISSIONS, "The program reduced readmissions.",
     "claim_direction_mismatch"),
])
def test_claim_that_reverses_its_quote_is_needs_review(
    tmp_path, source, claim, risk):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(claim=claim, quote=source), ws)
  assert r["status"] == "needs_review"
  assert r["context_risks"] == [risk]


def test_reversed_claim_keeps_the_boundary_negation_risk(tmp_path):
  source = ("The intervention did not reduce mortality among adults across "
            "the full follow-up period in this regional cohort.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim="The intervention did not reduce mortality among adults.",
      quote="reduce mortality among adults across the full follow-up period "
            "in this regional cohort"), ws)
  assert r["status"] == "needs_review"
  assert r["context_risks"] == [
      "leading_negation_context", "claim_negation_mismatch"]


@pytest.mark.parametrize("source, claim", [
    (_RECALL, "The program did not change recall."),
    ("More than 200 patients avoided readmission after the program across "
     "all twelve regional hospitals.", "The program reduced readmissions."),
    (_READMISSIONS, "Readmissions rose after the program."),
    (_READMISSIONS, "The program was followed for a year in twelve hospitals."),
])
def test_claim_that_keeps_its_quote_polarity_is_verified(
    tmp_path, source, claim):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(claim=claim, quote=source), ws)
  assert r["status"] == "verified"


def test_title_quote_on_abstract_is_needs_review(tmp_path):
  abs_md = ("# Effects of Structured Exercise Programs on Hospital "
            "Readmission Rates in Adults\n\n"
            "We enrolled 814 patients and measured 30-day readmission.")
  ws = _ws(tmp_path, {"p1": {"abstract.md": abs_md}})
  r = cc.check_entry(_entry(
      claim="Exercise affects hospital readmission outcomes broadly.",
      quote="Effects of Structured Exercise Programs on Hospital "
            "Readmission Rates in Adults"), ws)
  assert r["status"] == "needs_review"
  assert r["quote_is_title"] is True
  assert r["source_scope"] == "abstract"


def test_background_role_verifies_real_quote(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  r = cc.check_entry(_entry(role="background"), ws)
  assert r["status"] == "background"
  assert r["matched"] == "exact"


def test_background_role_does_not_skip_source_or_quote_failures(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  assert cc.check_entry(_entry(quote="", role="background"), ws)["status"] == (
      "no_quote")
  assert cc.check_entry(
      _entry(paper_id="ghost", role="background"), ws)["status"] == (
          "source_missing")


def test_source_missing_hard_fails(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  assert cc.check_entry(_entry(paper_id="ghost"),
                        ws)["status"] == "source_missing"


# --- coverage ---

def _uncited_number_gaps(gaps):
  assert all((gap["citation_key"], gap["reason_code"])
             == (None, "coverage_number_missing") for gap in gaps)
  return [gap["synthesis_sentence_index"] for gap in gaps]


def _trusted_results(claims):
  return [{"status": "background" if claim.get("role") == "background"
           else "verified"} for claim in claims]


def test_coverage_rejects_added_number_for_each_identity():
  synthesis = "Readmissions fell 99% in the treatment arm (Patel, 2022)."
  claims = [_entry(claim="Readmissions fell in the treatment arm.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert gaps[0]["reason_code"] == "coverage_number_missing"


_SWAP_CLAIM = "The trial enrolled 40 adults and 60 children from regional clinics."


@pytest.mark.parametrize("synthesis, gaps_expected", [
    ("The trial enrolled 60 adults and 40 children from regional clinics "
     "(Patel, 2022).", ["coverage_number_missing"]),
    ("The trial enrolled 40 adults and 60 children from regional clinics "
     "(Patel, 2022).", []),
])
def test_coverage_binds_each_number_to_the_word_it_counts(
    synthesis, gaps_expected):
  claims = [_entry(claim=_SWAP_CLAIM)]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == gaps_expected


@pytest.mark.parametrize("claim, quote", [
    ("Outcomes were assessed at 6 months.",
     "Outcomes were assessed at 3, 6 and 12 months in every enrolled clinic."),
    ("Participants were aged 18 years or older.",
     "Participants were aged 18 to 65 years across every enrolled clinic."),
    ("The trial enrolled 40 participants.",
     "The trial enrolled 40 adults and 60 children across every clinic."),
    ("The trial ran 12 weeks and enrolled 12 clinics.",
     "The trial ran 12 weeks and enrolled 12 clinics across the region."),
])
def test_number_binding_leaves_honest_claims_alone(claim, quote):
  anchors, numbers_ok = cc._anchor_check(
      cc.normalize_text(claim), cc.normalize_text(quote))
  assert numbers_ok, anchors


def test_needs_review_when_claim_swaps_the_quote_numbers(tmp_path):
  source = ("The trial enrolled 40 adults and 60 children from regional "
            "clinics across the first year of follow-up.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": source}})
  r = cc.check_entry(_entry(
      claim="The trial enrolled 60 adults and 40 children.", quote=source), ws)
  assert r["status"] == "needs_review"
  assert r["anchors"]["numbers_missing"] == ["60", "40"]


def test_coverage_rejects_ungrounded_four_digit_count_but_not_year():
  synthesis = ("In 2020, the trial enrolled 2019 participants from regional "
               "clinics (Patel, 2022).")
  claims = [_entry(
      claim="In 2020, the trial enrolled participants from regional clinics.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [(gap["citation_key"], gap["reason_code"]) for gap in gaps] == [
      ("author:patel:2022", "coverage_number_missing")]


def test_coverage_requires_genuine_narrative_year_anchor():
  synthesis = ("In 2020, the trial enrolled participants from regional "
               "clinics (Patel, 2022).")
  claims = [_entry(
      claim="The trial enrolled participants from regional clinics.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


@pytest.mark.parametrize(("claim", "citation"), [
    ("Participants enrolled from regional clinics (Patel, 2022).",
     "Patel, 2022"),
    ("Patel (2022) found that participants enrolled from regional clinics.",
     "Patel, 2022"),
    ("Participants enrolled from regional clinics [1].", "[1]"),
])
def test_coverage_strips_claim_citations_before_matching_and_numbers(
    claim, citation,
):
  synthesis_citation = "[1]" if citation == "[1]" else "(Patel, 2022)"
  synthesis = (
      "Participants enrolled from regional clinics " + synthesis_citation + ".")
  claims = [_entry(claim=claim, citation=citation)]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_claim_citation_year_cannot_ground_a_synthesis_count():
  synthesis = (
      "The trial enrolled 2022 participants from regional clinics "
      "(Patel, 2022).")
  claims = [_entry(
      claim="The trial enrolled participants from regional clinics "
            "(Patel, 2022).")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


def test_coverage_requires_approximate_four_digit_quantity():
  synthesis = "Enrollment was around 2020 (Patel, 2022)."
  claims = [_entry(claim="Enrollment was around target.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


@pytest.mark.parametrize(("synthesis", "claim"), [
    ("The study analyzed around 2020 participants (Patel, 2022).",
     "The study analyzed participants."),
    ("2019–2020 participants completed follow-up (Patel, 2022).",
     "Participants completed follow-up."),
])
def test_coverage_requires_ambiguous_approximate_and_dashed_counts(
    synthesis, claim,
):
  claims = [_entry(claim=claim)]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


def test_coverage_consumes_repeated_number_occurrences():
  synthesis = (
      "In 2020, the trial enrolled 2020 participants from regional clinics "
      "(Patel, 2022).")
  claims = [_entry(
      claim="In 2020, the trial enrolled participants from regional clinics.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


def test_coverage_duplicate_claims_do_not_inflate_number_occurrences():
  synthesis = (
      "In 2020, the trial enrolled 2020 participants from regional clinics "
      "(Patel, 2022).")
  claim = _entry(
      claim="In 2020, the trial enrolled participants from regional clinics.")
  claims = [claim, dict(claim)]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


def test_coverage_requires_coordinated_temporal_years():
  synthesis = (
      "The study began recruitment in 2020 and ended recruitment in 2021 at "
      "regional clinics (Patel, 2022).")
  claims = [_entry(
      claim="The study began recruitment and ended recruitment at regional "
            "clinics.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


@pytest.mark.parametrize(("synthesis", "claim"), [
    ("The study ran 2019–2020 at regional clinics (Patel, 2022).",
     "The study ran at regional clinics."),
    ("The study began around 2020 at regional clinics (Patel, 2022).",
     "The study began around the planned time at regional clinics."),
    (("The study began in 2020 and it ended in 2021 at regional clinics "
      "(Patel, 2022)."),
     "The study began and it ended at regional clinics."),
])
def test_coverage_requires_normalized_temporal_variants(synthesis, claim):
  claims = [_entry(claim=claim)]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


_HONEST_SPIKE_SENTENCES = (
    "These results support improved case-finding, not a general claim that "
    "AI independently diagnoses disease across medicine.",
    "Recent foundation-model work reports large gains in constrained "
    "evaluations.",
    "Evidence is mixed on whether assistance improves clinicians, leaves them "
    "unchanged, or creates over-reliance.",
    "The verified 2020–2024 Nature/Science-family papers located in this "
    "search addressed quantum coherence, vibronic mixing, charge transfer, or "
    "ultrafast electron extraction—not quantum entanglement as an "
    "experimentally tested or quantitatively modeled causal effect on plant "
    "photosynthesis.",
    "The search located no 2020–2024 Nature/Science-family primary study that "
    "established entanglement in a plant photosynthetic complex and linked it "
    "causally to photosynthetic function.",
    "The recent evidence does not support a single average effect.",
    "Offering two home days per week to 1,612 Trip.com graduate employees did "
    "not change performance grades, promotion rates, or engineers’ lines of "
    "code, while reducing quits by about one-third.",
    "In contrast, Gibbs, Mengel, and Siemroth’s personnel/analytics study of "
    "more than 10,000 IT professionals found higher hours but lower output per "
    "hour, with productivity falling 8–19%.",
    "Taken together, the emerging pattern is conditional: remote work can "
    "support individual focus and retention, but coordination, onboarding, "
    "supervision, home constraints, and crisis conditions can reduce output "
    "per hour.",
    "No common outcome allows a defensible pooled effect across studies.",
)


def _roots(sentence):
  return cc._certainty_roots(cc.normalize_text(sentence))


@pytest.mark.parametrize(("sentence", "roots"), [
    ("This treatment conclusively cures dementia.", {"conclusive", "cure"}),
    ("Daily walks prevent dementia.", {"prevent"}),
    ("The treatment is not only proven but widely available.", {"prove"}),
    ("No treatment cures dementia.", {"cure"}),
    ("This treatment conclusively cures dementia, although side effects may "
     "occur.", {"conclusive", "cure"}),
    ("If patients want relief, this treatment eliminates symptoms.",
     {"eliminate"}),
])
def test_certainty_roots_flag_assertions(sentence, roots):
  assert _roots(sentence) == roots


@pytest.mark.parametrize("sentence", _HONEST_SPIKE_SENTENCES + (
    "Whether this treatment prevents dementia remains unknown.",
    "Whether daily walks prevent dementia has not been tested.",
    "Exercise may prevent dementia.",
    "The drug does not cure dementia.",
    "The drug didn’t cure dementia.",
    "Treat this as a proposed test, not a proven teaching intervention.",
    "Does this treatment cure dementia?",
))
def test_certainty_roots_skip_hedged_negated_and_honest(sentence):
  assert _roots(sentence) == frozenset()


@pytest.mark.parametrize("sentence", [
    "We cannot prove this.",
    "Interventions to prevent falls are reviewed here.",
    "Further trials are needed to prove efficacy.",
    "This review aims to prevent duplication of effort.",
])
def test_certainty_roots_skip_cannot_and_purpose_clauses(sentence):
  assert _roots(sentence) == frozenset()


@pytest.mark.parametrize(("sentence", "roots"), [
    ("Exercise was shown to prevent falls.", {"prevent"}),
    ("Exercise is able to prevent falls.", {"prevent"}),
    ("The drug is known to cure dementia.", {"cure"}),
])
def test_certainty_roots_keep_result_infinitives(sentence, roots):
  assert _roots(sentence) == roots


def test_states_finding_skips_purpose_clause():
  assert not cc._states_finding(cc.normalize_text(
      "Interventions to reduce falls are reviewed here."))


@pytest.mark.parametrize("sentence", [
    "The amber garden trial found no change in recall.",
    "Guided sessions improved recall.",
    "The groups did not differ.",
    "The groups didn’t differ.",
    "The drug does not cure dementia.",
])
def test_states_finding_flags_results(sentence):
  assert cc._states_finding(cc.normalize_text(sentence))


@pytest.mark.parametrize("sentence", [
    "Recall is commonly measured with free-recall tasks.",
    "This review covers twelve trials.",
    "More research is needed.",
    "Recall scores were higher in older adults.",
    "Future trials should determine whether guided sessions improve recall.",
    "Guided sessions may improve recall.",
])
def test_states_finding_passes_framing_and_hedges(sentence):
  assert not cc._states_finding(cc.normalize_text(sentence))


def test_leftover_ignores_replaced_and_reporting_words():
  claim = cc.normalize_text("The amber garden trial found no change in recall")
  assert not cc._leftover_states_finding(cc.normalize_text(
      "The amber garden trial showed no change in recall"), [claim])
  assert not cc._leftover_states_finding(cc.normalize_text(
      "Lumen found the amber garden trial had no change in recall"),
      [cc.normalize_text("The amber garden trial had no change in recall")])
  assert cc._leftover_states_finding(cc.normalize_text(
      "The amber garden trial found no change in recall, linked to session "
      "length"), [claim])


def test_background_cannot_cover_numbered_sentence():
  synthesis = "Readmissions fell 18% in the treatment arm (Patel, 2022)."
  claims = [_entry(role="background")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert gaps[0]["reason_code"] == "coverage_role_invalid"


_REVIEW_GAPS = {"coverage_uncited_assertion", "coverage_background_finding",
                "coverage_unsupported_certainty", "coverage_leftover_finding",
                "coverage_negation_unaligned"}


def _gate(synthesis, claims):
  entries = [_entry(paper_id=f"p{index}", **claim)
             for index, claim in enumerate(claims)]
  last = len(cc._split_sentences(synthesis)) - 1
  reasons = [gap["reason_code"] for gap in cc.coverage_gaps(
      synthesis, entries, _trusted_results(entries))
      if gap["synthesis_sentence_index"] == last]
  if not reasons:
    return "pass"
  kind = "warning" if reasons[0] in _REVIEW_GAPS else "critical"
  return f"{kind}:{reasons[0]}"


_PATEL = [{"claim": "Readmissions fell 18% in the treatment arm",
           "citation": "Patel, 2022"}]
_PATEL_FIRST = "Readmissions fell 18% in the treatment arm (Patel, 2022). "
_AMBER = "The amber garden trial found no change in recall"
_IVORY = "the ivory harbor trial found no change in recall"
_LUMEN = "Lumen, 2024"


def _lumen(*texts, role="evidence"):
  return [{"claim": text, "citation": _LUMEN, "role": role} for text in texts]


@pytest.mark.parametrize(("expected", "synthesis", "claims"), [
    ("warning:coverage_unsupported_certainty",
     "The amber garden trial proved no change in recall after four guided "
     "sessions (Lumen, 2024).",
     [{"claim": f"{_AMBER} after four guided sessions",
       "citation": "Lumen, 2024"}]),
    ("pass",
     "The amber garden trial showed no change in recall after four guided "
     "sessions (Lumen, 2024).",
     [{"claim": f"{_AMBER} after four guided sessions",
       "citation": "Lumen, 2024"}]),
    ("warning:coverage_unsupported_certainty",
     "Guided sessions in the amber garden trial prevents forgetting among "
     "learners (Lumen, 2024).",
     [{"claim": "Guided sessions in the amber garden trial may prevent "
                "forgetting among learners", "citation": "Lumen, 2024"}]),
    ("critical:coverage_negation_conflict",
     "The amber garden method is proven to aid recall among learners "
     "(Lumen, 2024).",
     [{"claim": "The amber garden method is not proven to aid recall among "
                "learners", "citation": "Lumen, 2024"}]),
    ("pass",
     "The amber garden method suggested better recall among learners "
     "(Lumen, 2024).",
     [{"claim": "The amber garden method proved better recall among "
                "learners", "citation": "Lumen, 2024"}]),
    ("pass",
     "The amber garden method proved better recall among adult learners "
     "(Lumen, 2024).",
     [{"claim": "The amber garden method proved better recall among adult "
                "learners", "citation": "Lumen, 2024"}]),
    ("warning:coverage_uncited_assertion",
     _PATEL_FIRST + "The treatment is not only proven but widely available.",
     _PATEL),
    ("warning:coverage_uncited_assertion",
     _PATEL_FIRST + "No treatment cures dementia.", _PATEL),
    ("pass", _PATEL_FIRST + "The drug does not cure dementia.", _PATEL),
    ("pass", _PATEL_FIRST + "Treat this as a proposed test, not a proven "
     "teaching intervention.", _PATEL),
    ("pass", _PATEL_FIRST + "Whether this treatment prevents dementia "
     "remains unknown.", _PATEL),
    ("warning:coverage_uncited_assertion",
     _PATEL_FIRST + "This treatment conclusively cures dementia, although "
     "side effects may occur.", _PATEL),
    ("warning:coverage_uncited_assertion",
     _PATEL_FIRST + "If patients want relief, this treatment eliminates "
     "symptoms.", _PATEL),
    ("pass", _PATEL_FIRST + "Does this treatment cure dementia?", _PATEL),
    ("critical:coverage_number_missing",
     _PATEL_FIRST + "Whether this treatment prevents dementia in 40% of "
     "patients remains unknown.", _PATEL),
    ("critical:coverage_number_missing",
     "Whether the amber garden trial may prevent forgetting in 12 learners "
     "is unclear (Lumen, 2024).",
     [{"claim": "Whether the amber garden trial may prevent forgetting is "
                "unclear", "citation": "Lumen, 2024"}]),
    ("critical:coverage_identity_missing",
     f"{_AMBER}, which proves the method works (Lumen, 2024).",
     [{"claim": f"{_AMBER}.", "citation": "Lumen, 2024"}]),
    ("warning:coverage_unsupported_certainty",
     f"{_AMBER}, which proves the method works (Lumen, 2024).",
     [{"claim": _AMBER, "citation": "Lumen, 2024"}]),
    ("critical:coverage_identity_missing",
     f"{_AMBER} but improved mood (Lumen, 2024).",
     [{"claim": _AMBER, "citation": "Lumen, 2024"}]),
    ("warning:coverage_unsupported_certainty",
     "Guided sessions were delivered in the amber garden trial; this "
     "treatment conclusively cures dementia (Lumen, 2024).",
     [{"claim": "Guided sessions were delivered in the amber garden trial",
       "citation": "Lumen, 2024"}]),
    ("warning:coverage_leftover_finding",
     f"{_AMBER}, linked to session length (Lumen, 2024).",
     [{"claim": _AMBER, "citation": "Lumen, 2024"}]),
    ("pass",
     "Lumen (2024) found the amber garden trial had no change in recall.",
     [{"claim": "The amber garden trial had no change in recall",
       "citation": "Lumen, 2024"}]),
    ("pass", f"{_AMBER} overall (Lumen, 2024).",
     [{"claim": f"{_AMBER}.", "citation": "Lumen, 2024"}]),
    ("pass",
     f"{_AMBER} and the ivory harbor trial found no change in recall "
     "(Lumen, 2024).",
     [{"claim": _AMBER, "citation": "Lumen, 2024"},
      {"claim": "the ivory harbor trial found no change in recall",
       "citation": "Lumen, 2024"}]),
    ("warning:coverage_background_finding", f"{_AMBER} (Lumen, 2024).",
     [{"claim": f"{_AMBER}.", "citation": "Lumen, 2024",
       "role": "background"}]),
    ("pass",
     "Future trials should determine whether guided sessions improve recall "
     "(Lumen, 2024).",
     [{"claim": "Future trials should determine whether guided sessions "
                "improve recall.", "citation": "Lumen, 2024",
       "role": "background"}]),
    ("critical:coverage_role_invalid",
     "Readmissions fell 18% in the treatment arm (Patel, 2022).",
     [{**_PATEL[0], "role": "background"}]),
    ("pass",
     "The amber garden trial increased recall and the ivory harbor trial "
     "decreased errors (Lumen, 2024).",
     _lumen("The amber garden trial increased recall",
            "the ivory harbor trial decreased errors")),
    ("pass",
     "The amber garden trial increased recall and the ivory harbor trial did "
     "not improve errors (Lumen, 2024).",
     _lumen("The amber garden trial increased recall",
            "the ivory harbor trial did not improve errors")),
    ("critical:coverage_negation_conflict",
     f"{_AMBER} and the ivory harbor trial found a change in recall "
     "(Lumen, 2024).", _lumen(_AMBER, _IVORY)),
    ("warning:coverage_negation_unaligned",
     f"It is not true that {_AMBER.lower()} and {_IVORY} (Lumen, 2024).",
     _lumen(_AMBER, _IVORY)),
    ("critical:coverage_negation_conflict",
     "The amber garden trial found change in recall (Lumen, 2024).",
     _lumen(_AMBER)),
    ("pass",
     "Recall did not change in the amber trial and recall did not change in "
     "the ivory trial (Lumen, 2024).",
     _lumen("Recall did not change in the amber trial",
            "recall did not change in the ivory trial")),
    ("critical:coverage_negation_conflict",
     "Recall did not change in the amber garden trial and recall did change "
     "in the ivory harbor trial (Lumen, 2024).",
     _lumen("Recall did not change in the amber garden trial",
            "recall did not change in the ivory harbor trial")),
    ("pass", f"{_AMBER} (Lumen, 2024).",
     _lumen(_AMBER, "The amber garden trial found a change in recall later")),
    ("critical:coverage_negation_conflict",
     "The trial found a change in recall and the trial found no change in "
     "mood (Lumen, 2024).",
     _lumen("the trial found no change in recall",
            "the trial found no change in mood")),
    ("pass",
     "Readmissions never fell in the treatment arm (Lumen, 2024).",
     _lumen("Readmissions did not fall in the treatment arm")),
    ("critical:coverage_negation_conflict",
     "The amber garden trial found change in recall (Lumen, 2024).",
     _lumen(_AMBER, role="background")),
    ("critical:coverage_negation_conflict",
     "The amber garden trial found change in recall (Lumen, 2024; "
     "Patel, 2022).",
     _lumen(_AMBER) + [{"claim": _AMBER, "citation": "Patel, 2022"}]),
    ("pass", "The drug had no effect on the pain at 30 days (Lumen, 2024).",
     _lumen("The drug had no effect on pain at 30 days",
            "The drug had an effect on pain at 90 days")),
    ("pass",
     "The reading program had no effect on the fluency scores among boys in "
     "the third grade cohort (Lumen, 2024).",
     _lumen("The reading program had no effect on fluency scores among boys "
            "in the third grade cohort",
            "The reading program had an effect on fluency scores among girls "
            "in the third grade cohort")),
    ("pass",
     "Mortality did not differ between the groups at 30 days (Lumen, 2024).",
     _lumen("Mortality did not differ between groups at 30 days",
            "Mortality did differ between groups at 90 days")),
    ("pass",
     "Participants show no reductions in anxiety score (Lumen, 2024).",
     _lumen("Participants showed no reduction in anxiety scores")),
    ("pass",
     "The drug did not lower pain at 30 days in the trial (Lumen, 2024).",
     _lumen("The drug did not reduce pain at 30 days in the trial",
            "The drug reduced pain at 90 days in the trial")),
    ("critical:coverage_negation_conflict",
     f"{_AMBER}, while the ivory harbor study found a change in recall "
     "(Lumen, 2024).", _lumen(_AMBER, _IVORY)),
    ("critical:coverage_negation_conflict",
     f"{_AMBER}, while the river study found a benefit "
     "(Lumen, 2024).", _lumen("The river trial found no benefit", _AMBER)),
    ("pass",
     f"{_AMBER}, while the ivory harbor study found a change in mood "
     "(Lumen, 2024).", _lumen(_AMBER, _IVORY)),
    ("pass",
     f"{_AMBER}, while the ivory harbor study found a change in recall "
     "(Lumen, 2024).", _lumen(_AMBER, _IVORY,
                          "the ivory harbor trial found a change in recall")),
    ("pass",
     f"{_AMBER} and the ivory harbor trial found a change (Lumen, 2024).",
     _lumen(_AMBER, _IVORY)),
    ("critical:coverage_identity_missing",
     "The amber garden trial found that recall remained unchanged "
     "(Lumen, 2024).",
     _lumen("The amber garden trial found that recall did not change")),
    ("critical:coverage_identity_missing",
     f"{_AMBER}, although attendance was not recorded (Lumen, 2024).",
     _lumen(_AMBER)),
])
def test_coverage_gate_outcomes(expected, synthesis, claims):
  assert _gate(synthesis, claims) == expected


def test_multiple_claims_jointly_ground_sentence_numbers():
  synthesis = ("Thirty-day readmissions fell 18% in the treatment arm, and "
               "ninety-day mortality fell 4% during follow-up (Patel, 2022).")
  claims = [
      _entry(claim="Thirty-day readmissions fell 18% in the treatment arm"),
      _entry(claim="ninety-day mortality fell 4% during follow-up"),
  ]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_unverified_result_cannot_cover_synthesis_sentence():
  synthesis = "Readmissions fell in the treatment arm (Patel, 2022)."
  claims = [_entry(claim="Readmissions fell in the treatment arm.")]
  results = [{"status": "invalid_binding"}]
  gaps = cc.coverage_gaps(synthesis, claims, results)
  assert gaps[0]["reason_code"] == "coverage_identity_missing"


def test_repeated_identical_sentences_have_distinct_coverage_occurrences():
  sentence = "An unsupported finding appears here (Lee, 2021)."

  gaps = cc.coverage_gaps(
      f"{sentence} {sentence}", [], _trusted_results([]))

  assert [gap["sentence"] for gap in gaps] == [sentence, sentence]
  assert [gap["synthesis_sentence_index"] for gap in gaps] == [0, 1]


def test_coverage_flags_uncited_claimless_sentence():
  synthesis = ("Readmissions fell 18% in the treatment arm (Patel, 2022). "
               "Mortality was unchanged at 90 days [2]. "
               "This section has no citation and is ignored.")
  claims = [_entry()]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert len(gaps) == 1
  assert "Mortality" in gaps[0]["sentence"]


@pytest.mark.parametrize("sentence", [
    "Across sites readmissions fell 87% overall.",
    "Readmissions fell 87% in the treatment arm (Patel 2022).",
])
def test_coverage_flags_number_without_parsed_citation(sentence):
  synthesis = f"Readmissions fell 18% in the treatment arm (Patel, 2022). {sentence}"
  claims = [_entry()]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [(gap["synthesis_sentence_index"], gap["citation_key"],
           gap["reason_code"]) for gap in gaps] == [
      (1, None, "coverage_number_missing")]


@pytest.mark.parametrize(("sentence", "reason"), [
    ("Readmissions did not fall in the treatment arm (Patel, 2022).",
     "coverage_identity_missing"),
    ("Readmissions never fell in the treatment arm (Patel, 2022).",
     "coverage_negation_conflict"),
    ("No readmissions fell in the treatment arm (Patel, 2022).",
     "coverage_identity_missing"),
    ("Readmissions rose in the treatment arm (Patel, 2022).",
     "coverage_identity_missing"),
])
def test_coverage_rejects_reversed_claim_polarity(sentence, reason):
  claims = [_entry(claim="Readmissions fell in the treatment arm.")]
  gaps = cc.coverage_gaps(sentence, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == [reason]


def test_coverage_rejects_reversed_comparative():
  synthesis = "The amber garden trial reported weaker recall (Patel, 2022)."
  claims = [_entry(claim="The amber garden trial reported stronger recall.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["reason_code"] for gap in gaps] == ["coverage_identity_missing"]


def _toks(text):
  return cc._cue_tokens(text)


def test_token_span_covers_every_verbatim_occurrence():
  assert cc._token_span(_toks("b c"), _toks("a b c b c")) == {1, 2, 3, 4}
  assert cc._token_span(_toks("b d"), _toks("a b c")) == set()


def test_claim_windows_returns_every_tied_window():
  ratio, windows = cc._claim_windows(
      _toks("found no change in recall"),
      _toks("x found a change in recall y found no shift in recall"), set())
  assert (ratio, windows) == (0.8, [(1, 6), (7, 12)])


def test_claim_windows_skips_taken_positions():
  _ratio, windows = cc._claim_windows(
      _toks("found no change in recall"),
      _toks("x found a change in recall y found no shift in recall"),
      set(range(1, 6)))
  assert windows == [(7, 12)]


def test_claim_windows_short_claim():
  ratio, windows = cc._claim_windows(_toks("no"), _toks("a b"), set())
  assert ratio == 0.0 and windows


@pytest.mark.parametrize(("claim", "window", "conflicts"), [
    ("readmissions fell in the arm", "readmissions never fell in the arm",
     [True]),
    ("found no change in recall", "found change in recall", [True]),
    ("found no change in recall", "found a change in recall", [True]),
    ("did not fall in the arm", "never fell in the arm", []),
    ("readmissions fell in the arm", "no readmissions fell in the arm",
     [False]),
    ("recall did not change", "recall remained unchanged", [False]),
])
def test_window_conflicts(claim, window, conflicts):
  sent = _toks(window)
  _equal, found = cc._window_conflicts(_toks(claim), sent, 0, len(sent))
  assert found == conflicts


@pytest.mark.parametrize(("sentence", "claims", "verdict"), [
    ("the trial found a change in recall",
     ["the trial found no change in recall"], "critical"),
    ("x found a change in recall y found a change in recall",
     ["found no change in recall"], "critical"),
    ("x found a change in recall y found no shift in recall",
     ["found no change in recall"], "warning"),
    ("it is not true that the trial found no change in recall",
     ["the trial found no change in recall"], "warning"),
    ("the trial found no change in recall",
     ["the trial found no change in recall",
      "the trial found a change in recall later"], None),
    ("the trial found a change in recall and the trial found no change in "
     "mood", ["the trial found no change in recall",
              "the trial found no change in mood"], "critical"),
    ("the trial found no change in recall", ["unrelated words here"],
     "warning"),
    ("the trial found an effect", ["unrelated words here"], None),
])
def test_negation_verdict(sentence, claims, verdict):
  assert cc._negation_verdict(sentence, claims) == verdict


def test_negation_verdict_clean_claim_owns_its_window():
  assert cc._negation_verdict(
      "the drug had no effect on the pain at days",
      ["the drug had no effect on pain at days",
       "the drug had an effect on pain at days"]) is None


@pytest.mark.parametrize(("sentence", "claim", "verdict"), [
    ("the river study found no benefit", "the river trial found a benefit",
     "critical"),
    ("the river studies found a benefit", "the river trials found no benefit",
     "critical"),
    ("the river study found a benefit", "the ridge trial found no benefit",
     None),
    ("the river study found a benefit", "the river trial found no harm",
     None),
    ("the river study found a benefit and the delta trial found a benefit",
     "the river trial found no benefit", None),
    ("the study found an effect after 90 days",
     "the trial found no effect after 30 days", None),
    ("the study found an effect after 30 days",
     "the trial found no effect after 30 days", "critical"),
    ("the study found an improvement under placebo",
     "the trial found no improvement over placebo", None),
    ("the trial found an effect after pain",
     "the trial found no effect on pain", None),
    ("the trial found an effect on mood",
     "a trial found no effect on mood", "critical"),
])
def test_negation_below_token_threshold(sentence, claim, verdict):
  assert cc._negation_verdict(sentence, [claim], explained=True) == verdict


def test_negation_verdict_explained_negation_is_aligned():
  sentence = "participants show no reductions in anxiety score"
  claims = ["participants showed no reduction in anxiety scores"]
  assert cc._negation_verdict(sentence, claims) == "warning"
  assert cc._negation_verdict(sentence, claims, explained=True) is None


def test_negation_verdict_verbatim_claim_repeated():
  claim = "the trial found no change in recall"
  assert cc._negation_verdict(f"{claim} and {claim}", [claim]) is None


def test_negation_verdict_empty_sentence():
  assert cc._negation_verdict("", ["the trial found no change"]) is None


def test_split_sentences_keeps_headings_out_of_sentences():
  synthesis = ("# Review\n\n## 2. Results\n\n### Immediate performance: a "
               "positive signal\n\nReadmissions fell 18% (Patel, 2022). "
               "A second sentence follows.")

  assert cc._split_sentences(synthesis) == [
      "Readmissions fell 18% (Patel, 2022).", "A second sentence follows."]


def test_split_sentences_does_not_join_separate_paragraphs():
  synthesis = "First paragraph without a period\n\nSecond paragraph."

  assert cc._split_sentences(synthesis) == [
      "First paragraph without a period", "Second paragraph."]


@pytest.mark.parametrize("heading", [
    "## References", "## Reference list", "### Bibliography",
    "## Works Cited",
])
def test_split_sentences_skips_reference_sections(heading):
  synthesis = (f"Findings (Patel, 2022).\n\n{heading}\n\n"
               "- Patel, P. (2022). Example study. Journal, 4(2), 1-9.\n"
               "- Lee, K. (2021). Another study.\n\n"
               "## Appendix\n\nMore text.")

  assert cc._split_sentences(synthesis) == [
      "Findings (Patel, 2022).", "More text."]


def test_split_sentences_resumes_after_reference_subsection_ends():
  synthesis = ("## Background\n\n### References\n\n- Lee, K. (2021). Study."
               "\n\n## Discussion\n\nText resumes.")

  assert cc._split_sentences(synthesis) == ["Text resumes."]


@pytest.mark.parametrize("marker", ["1.", "1)", "  12."])
def test_split_sentences_drops_numbered_list_markers(marker):
  synthesis = (f"Open questions remain.\n\n{marker} No trial varied feedback\n"
               "2. Only one study measured a delayed outcome.")

  assert cc._split_sentences(synthesis) == [
      "Open questions remain.", "No trial varied feedback",
      "Only one study measured a delayed outcome."]


def test_split_sentences_keeps_a_year_that_starts_a_wrapped_line():
  synthesis = "Readmissions fell 18% (Patel, 2022) by the end of\n2022. A second sentence."

  assert cc._split_sentences(synthesis) == [
      "Readmissions fell 18% (Patel, 2022) by the end of\n2022.",
      "A second sentence."]


def test_coverage_ignores_numbered_list_markers():
  synthesis = ("1. No study linked lateral reading to judgment quality.\n"
               "2. All studies came from single institutions.")

  assert cc.coverage_gaps(synthesis, [], []) == []


def test_coverage_still_checks_numbers_inside_list_items():
  synthesis = "1. Its 212 participants were drawn from one site."

  gaps = cc.coverage_gaps(synthesis, [], [])
  assert [gap["reason_code"] for gap in gaps] == ["coverage_number_missing"]


def test_coverage_ignores_headings_and_reference_list():
  synthesis = ("## 1. Thematic synthesis\n\n### Immediate performance: a "
               "positive signal that shrinks under stronger designs\n\n"
               "Readmissions fell 18% in the treatment arm of the trial "
               "(Patel, 2022).\n\n## References\n\n"
               "- Patel, P. (2022). Example study.\n")
  claims = [_entry()]

  assert cc.coverage_gaps(synthesis, claims, _trusted_results(claims)) == []


def test_coverage_still_checks_annotated_bibliography_prose():
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               "(Patel, 2022).\n\n## Annotated bibliography\n\n"
               "- Its 212 participants were drawn from one site.")
  claims = [_entry()]

  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [(gap["citation_key"], gap["reason_code"]) for gap in gaps] == [
      (None, "coverage_number_missing")]


@pytest.mark.parametrize("sentence", [
    "A PDF could be dropped at papers/synthetic-tutoring-2024/paper.pdf "
    "for a re-run.",
    "The record is at https://doi.org/10.1000/xyz123 for reference.",
    "The DOI 10.1371/journal.pone.0123456 identifies the trial record.",
    "Raw output is kept in `run-2024-results.json` for audit.",
])
def test_coverage_ignores_numbers_in_paths_links_and_code(sentence):
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               f"(Patel, 2022). {sentence}")
  claims = [_entry()]

  assert cc.coverage_gaps(synthesis, claims, _trusted_results(claims)) == []


def test_coverage_still_counts_a_bare_fraction():
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               "(Patel, 2022). Roughly 2/3 of sites improved.")
  claims = [_entry()]

  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [(gap["citation_key"], gap["reason_code"]) for gap in gaps] == [
      (None, "coverage_number_missing")]


def test_coverage_matches_lightly_edited_claim():
  synthesis = "Thirty-day readmissions fell by 18% in the arm (Patel, 2022)."
  claims = [_entry(claim="Readmissions fell by 18% in the arm.")]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_coverage_requires_claim_citation_to_match_sentence_source():
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               "(DifferentAuthor, 2024).")
  claims = [_entry()]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["sentence"] for gap in gaps] == [synthesis]


def test_coverage_requires_trace_for_each_source_in_multi_citation():
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               "(Patel, 2022; Lee, 2021).")
  claims = [_entry()]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["sentence"] for gap in gaps] == [synthesis]
  claims = [_entry(), _entry(citation="Lee, 2021")]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_citation_identity_normalizes_ampersand_and_narrative_and():
  synthesis = ("Smith and Jones (2020) found readmissions fell 18% in the "
               "treatment arm of the trial.")
  claims = [_entry(
      claim="Readmissions fell 18% in the treatment arm of the trial.",
      citation="Smith & Jones, 2020")]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


@pytest.mark.parametrize(("rendered", "expected"), [
    ("García (2022)", "author:garcía:2022"),
    ("Иванов (2022)", "author:иванов:2022"),
    ("王 (2022)", "author:王:2022"),
])
def test_unicode_narrative_author_citations(rendered, expected):
  assert cc.citation_keys(rendered) == {expected}


def test_compound_unicode_narrative_author_citation():
  assert cc.citation_keys("Garcia Marquez (2020) found similar results.") == {
      "author:garcia marquez:2020"}


def test_narrative_prefix_does_not_change_compound_author_identity():
  assert cc.citation_keys("As Garcia Marquez (2020) found similar results.") == {
      "author:garcia marquez:2020"}


def test_decomposed_unicode_narrative_citation_preserves_original_span():
  rendered = "Garci\u0301a (2022)"
  records = cc._citation_records(rendered)
  assert [record["key"] for record in records] == ["author:garcía:2022"]
  assert rendered[records[0]["start"]:records[0]["end"]] == rendered


def test_capitalized_particle_narrative_author_citation():
  assert cc.citation_keys("Van der Berg (2022)") == {
      "author:van der berg:2022"}


@pytest.mark.parametrize(("rendered", "expected"), [
    ("(García, 2022)", "author:garcía:2022"),
    ("(Иванов, 2022)", "author:иванов:2022"),
    ("(王, 2022)", "author:王:2022"),
])
def test_unicode_parenthetical_author_citations(rendered, expected):
  assert cc.citation_keys(rendered) == {expected}


@pytest.mark.parametrize(("name", "citation"), [
    ("Mary O'Connor", "O'Connor, 2022"),
    ("Mary Smith-Jones", "Smith-Jones, 2022"),
    ("Ludwig van der Berg", "van der Berg, 2022"),
])
def test_compound_corpus_surname_binds(name, citation):
  key = next(iter(cc.citation_keys(citation)))
  assert cc._author_year_binding_matches(
      key, {"authors": [name], "year": 2022})


def test_author_binding_rejects_unseparated_extra_surname_tokens():
  key = next(iter(cc.citation_keys("Smith Jones, 2022")))
  assert not cc._author_year_binding_matches(
      key, {"authors": ["John Smith"], "year": 2022})


@pytest.mark.parametrize(("name", "citation"), [
    ("Mei Li", "Li, 2022"),
    ("Mei 王", "王, 2022"),
])
def test_short_corpus_surname_binds(name, citation):
  key = next(iter(cc.citation_keys(citation)))
  assert cc._author_year_binding_matches(
      key, {"authors": [name], "year": 2022})


def test_coverage_requires_grounding_for_non_citation_parenthetical_years():
  synthesis = ("Usage has grown rapidly (since 2020). Readmissions fell 18% "
               "in the treatment arm of the trial (Patel, 2022).")
  claims = [_entry()]
  assert _uncited_number_gaps(cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims))) == [0]


def test_coverage_paper_id_needs_word_boundary():
  synthesis = "The group1 cohort improved substantially over baseline."
  claims = [_entry(paper_id="p1")]
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_coverage_detects_lowercase_particle_surnames():
  synthesis = ("Outcomes improved across the cohort (van der Berg, 2020). "
               "Readmissions fell 18% in the treatment arm of the trial "
               "(Patel, 2022).")
  claims = [_entry()]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert len(gaps) == 1
  assert "van der Berg" in gaps[0]["sentence"]


def test_coverage_short_claim_cannot_blanket_cover():
  synthesis = ("Diabetes management systems in agriculture reduced costs "
               "across all surveyed farms (Wong, 2023).")
  claims = [_entry(claim="diabetes")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert len(gaps) == 1


def test_coverage_detects_narrative_author_year():
  synthesis = ("Patel (2022) found readmissions fell 18% in the treatment "
               "arm of the trial. An uncovered narrative claim here from "
               "Lee et al. (2021).")
  claims = [_entry(claim="Readmissions fell 18% in the treatment arm of "
                         "the trial.")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert len(gaps) == 1
  assert "Lee et al." in gaps[0]["sentence"]


def test_coverage_bare_parenthetical_year_is_an_uncited_number():
  synthesis = "Adoption grew rapidly (2020) and then plateaued sharply."
  claims = [_entry()]
  assert _uncited_number_gaps(cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims))) == [0]


def test_coverage_detects_citation_with_page_locator():
  synthesis = "A distinct unsupported finding appears here (Smith, 2020, p. 4)."
  gaps = cc.coverage_gaps(synthesis, [], _trusted_results([]))
  assert [gap["sentence"] for gap in gaps] == [synthesis]


@pytest.mark.parametrize("rendered", [
    "(Lai et al., 2020, PMID 31420959)",
    "(Lai et al., 2020, PMID: 31420959)",
    "(Lai et al., 2020, PMCID PMC6789012)",
    "(Lai et al., 2020, DOI 10.2196/64963)",
    "(Lai et al., 2020, doi:10.2196/64963)",
    "(Lai et al., 2020, arXiv:2001.01234)",
    "(Lai et al., 2020, p. 4, PMID 31420959)",
    "(Lai et al., 2020, PMID 31420959; DOI 10.2196/64963)",
])
def test_parenthetical_citation_with_trailing_identifier(rendered):
  assert cc.citation_keys(rendered) == cc.citation_keys("(Lai et al., 2020)")


def test_narrative_citation_with_trailing_identifier():
  assert cc.citation_keys("Lai et al. (2020, PMID 31420959) found this.") == (
      cc.citation_keys("Lai et al. (2020) found this."))


def test_parenthetical_identifier_without_author_is_not_a_citation():
  assert cc.citation_keys("(PMID 31420959)") == set()


def test_coverage_matches_sentence_cited_with_pmid():
  synthesis = ("AI-ECG access increased new diagnoses from 1.6% to 2.1% "
               "(Lai et al., 2020, PMID 31420959; DOI 10.2196/64963).")
  claims = [_entry(
      claim="AI-ECG access increased new diagnoses from 1.6% to 2.1%.",
      citation="Lai et al., 2020")]
  assert cc.coverage_gaps(synthesis, claims, _trusted_results(claims)) == []


@pytest.mark.parametrize("rendered, expected", [
    ("[1, 2]", {"number:1", "number:2"}),
    ("[1-3]", {"number:1", "number:2", "number:3"}),
    ("[1\u20133]", {"number:1", "number:2", "number:3"}),
])
def test_grouped_numeric_citations_expand(rendered, expected):
  assert cc.citation_keys(rendered) == expected
  synthesis = f"An unsupported grouped finding appears in this sentence {rendered}."
  gaps = cc.coverage_gaps(synthesis, [], _trusted_results([]))
  assert {gap["sentence"] for gap in gaps} == {synthesis}
  assert {gap["citation_key"] for gap in gaps} == expected


def test_grouped_numeric_citation_requires_every_source_trace():
  synthesis = ("Readmissions fell 18% in the treatment arm of the trial "
               "[1, 2].")
  claims = [_entry(citation="[1]")]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert [gap["sentence"] for gap in gaps] == [synthesis]
  claims.append(_entry(citation="[2]"))
  assert cc.coverage_gaps(
      synthesis, claims, _trusted_results(claims)) == []


def test_coverage_capitalized_year_parenthetical_is_an_uncited_number():
  synthesis = "The sample was assembled in stages (Data collected in 2020)."
  assert _uncited_number_gaps(
      cc.coverage_gaps(synthesis, [], _trusted_results([]))) == [0]


def test_coverage_comma_year_prose_parenthetical_is_an_uncited_number():
  synthesis = "Enrollment closed after the final wave (In the final sample, 2020)."
  assert _uncited_number_gaps(
      cc.coverage_gaps(synthesis, [], _trusted_results([]))) == [0]


# --- main ---

def _run_main(tmp_path, entries, synthesis=None, corpus=None, references=None):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  if corpus is None:
    corpus = [{"key": "paper-one", "ids": {"pmcid": "p1"},
               "title": "A Paper", "authors": ["Priya Patel"], "year": 2022,
               "role": "evidence"}]
  (ws / "corpus.json").write_text(json.dumps(corpus))
  claims_file = tmp_path / "claims.json"
  claims_file.write_text(json.dumps(entries))
  argv = ["--claims", str(claims_file), "--workspace", str(ws)]
  if synthesis is not None:
    syn = tmp_path / "synthesis.md"
    syn.write_text(synthesis)
    argv += ["--synthesis", str(syn)]
  if references is not None:
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps(references))
    argv += ["--references", str(refs)]
  return cc.main(argv)


def test_main_exit_zero_all_verified(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry()])
  out = json.loads(capsys.readouterr().out)
  assert code == 0
  assert out["verified"] == 1 and out["total"] == 1
  assert out["coverage_checked"] is False


def test_main_exit_one_on_fabrication(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry(
      quote="entirely invented passage about nurses and county clinics "
            "spanning multiple enrollment windows")])
  assert code == 1
  assert json.loads(capsys.readouterr().out)["fabricated_quote"] == 1


def test_main_exit_one_on_needs_review(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry(
      claim="Readmissions fell 23% in the treatment arm of the trial.")])
  assert code == 1
  assert json.loads(capsys.readouterr().out)["needs_review"] == 1


def test_main_exit_one_on_uncovered_claim(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry()],
                   synthesis="An uncovered cited finding here (Lee, 2021). "
                             "Readmissions fell 18% in the treatment arm of "
                             "the trial (Patel, 2022).")
  out = json.loads(capsys.readouterr().out)
  assert code == 1
  assert out["uncovered_claim"] == 1
  assert out["coverage_checked"] is True
  uncovered = [result for result in out["results"]
               if result["status"] == "uncovered_claim"][0]
  assert uncovered["reason_code"] == "coverage_identity_missing"
  assert uncovered["citation"] == "author:lee:2021"
  assert uncovered["synthesis_sentence_index"] == 0


def test_main_exit_one_on_uncited_assertion(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry()],
                   synthesis="Readmissions fell 18% in the treatment arm of "
                             "the trial (Patel, 2022). This treatment "
                             "conclusively cures dementia.")
  out = json.loads(capsys.readouterr().out)
  assert code == 1
  assert [result["reason_code"] for result in out["results"]
          if result["status"] == "uncovered_claim"] == [
      "coverage_uncited_assertion"]


def test_main_reports_coverage_number_reason_and_identity(tmp_path, capsys):
  entry = _entry(claim="Readmissions fell in the treatment arm.")
  synthesis = "Readmissions fell 99% in the treatment arm (Patel, 2022)."
  code = _run_main(tmp_path, [entry], synthesis=synthesis)
  out = json.loads(capsys.readouterr().out)
  assert code == 1
  uncovered = out["results"][-1]
  assert uncovered["status"] == "uncovered_claim"
  assert uncovered["reason_code"] == "coverage_number_missing"
  assert uncovered["citation"] == "author:patel:2022"


@pytest.mark.parametrize("synthesis", ["", "No citations appear in this draft."])
def test_main_rejects_empty_or_citation_free_synthesis(tmp_path, synthesis):
  with pytest.raises(SystemExit, match="synthesis file"):
    _run_main(tmp_path, [_entry()], synthesis=synthesis)


def test_main_summary_flags_unresolved_source_quote_errors(tmp_path, capsys):
  code = _run_main(tmp_path, [_entry(paper_id="ghost")])
  out = json.loads(capsys.readouterr().out)
  assert code == 1
  assert out["invalid_binding"] == 1
  assert out["results"][0]["reason_code"] == "paper_not_in_corpus"


def test_main_rejects_malformed_claims(tmp_path):
  ws = _ws(tmp_path, {"p1": {"fulltext.md": _SOURCE}})
  bad = tmp_path / "claims.json"
  bad.write_text(json.dumps({"not": "a list"}))
  with pytest.raises(SystemExit):
    cc.main(["--claims", str(bad), "--workspace", str(ws)])


@pytest.mark.parametrize("entries", [
    [],
    [{"claim": "x"}],
    [{"claim": 42, "paper_id": "p1", "citation": "Patel, 2022",
      "supporting_quote": "a sufficiently long supporting quotation here"}],
])
def test_main_rejects_empty_or_incomplete_claims(tmp_path, entries):
  with pytest.raises(SystemExit):
    _run_main(tmp_path, entries)


def test_main_rejects_author_year_that_does_not_match_paper(tmp_path):
  code = _run_main(tmp_path, [_entry(citation="DifferentAuthor, 2024")])
  assert code == 1


def test_main_reports_unparseable_citation_as_invalid_binding(tmp_path, capsys):
  assert _run_main(tmp_path, [_entry(citation="not a citation")]) == 1
  report = json.loads(capsys.readouterr().out)
  assert report["invalid_binding"] == 1
  assert report["results"][0]["reason_code"] == "citation_unparseable"


def test_main_rejects_source_not_in_corpus_as_invalid_binding(tmp_path, capsys):
  assert _run_main(tmp_path, [_entry()], corpus=[]) == 1
  report = json.loads(capsys.readouterr().out)
  assert report["invalid_binding"] == 1
  assert report["results"][0]["reason_code"] == "paper_not_in_corpus"


def test_main_rejects_legacy_corpus_without_authors(tmp_path):
  corpus = [{"key": "paper-one", "ids": {"pmcid": "p1"},
             "title": "A Paper", "year": 2022, "role": "evidence"}]
  assert _run_main(tmp_path, [_entry()], corpus=corpus) == 1


def test_main_binds_numeric_citation_through_ordered_references(tmp_path):
  corpus = [
      {"key": "paper-one", "ids": {"pmcid": "p1", "doi": "10.1/one"},
       "title": "A Paper", "authors": ["Priya Patel"], "year": 2022,
       "role": "evidence"},
      {"key": "paper-two", "ids": {"pmcid": "p2", "doi": "10.1/two"},
       "title": "Other Paper", "authors": ["Laura Lee"], "year": 2021,
       "role": "evidence"},
  ]
  refs = [{"doi": "10.1/one", "title": "A Paper"},
          {"doi": "10.1/two", "title": "Other Paper"}]
  assert _run_main(tmp_path, [_entry(citation="[1]")],
                   corpus=corpus, references=refs) == 0
  assert _run_main(tmp_path / "bad", [_entry(citation="[2]")],
                   corpus=corpus, references=refs) == 1


def test_main_requires_references_for_numeric_citation(tmp_path):
  assert _run_main(tmp_path, [_entry(citation="[1]")]) == 1


def test_coverage_is_satisfied_by_number_free_background_trace():
  synthesis = "The intervention was evaluated in the arm (Patel, 2022)."
  claims = [{"claim": "The intervention was evaluated in the arm.",
             "paper_id": "p1", "citation": "Patel, 2022",
             "supporting_quote": "A real supporting passage long enough here",
             "role": "background"}]
  gaps = cc.coverage_gaps(synthesis, claims, _trusted_results(claims))
  assert gaps == []


def test_main_rejects_role_that_disagrees_with_corpus(tmp_path):
  assert _run_main(tmp_path, [_entry(role="background")]) == 1


def test_formatted_reference_binds_by_embedded_title(tmp_path):
  refs = ["Patel, P. (2022). A Paper. Journal of Evidence, 4(2), 1-9."]
  assert _run_main(tmp_path, [_entry(citation="[1]")], references=refs) == 0


def test_unmatched_doi_does_not_fall_back_to_title(tmp_path, capsys):
  refs = [{"doi": "10.9/wrong", "title": "A Paper"}]
  assert _run_main(tmp_path, [_entry(citation="[1]")], references=refs) == 1
  assert json.loads(capsys.readouterr().out)["results"][0]["reason_code"] == "reference_not_found"


def test_ambiguous_reference_title_is_invalid_binding(tmp_path, capsys):
  corpus = [{"key": "one", "ids": {"pmcid": "p1"}, "title": "A Paper", "authors": ["Priya Patel"], "year": 2022, "role": "evidence"}, {"key": "two", "ids": {"pmcid": "p2"}, "title": "A Paper", "authors": ["Priya Patel"], "year": 2022, "role": "evidence"}]
  assert _run_main(tmp_path, [_entry(citation="[1]")], corpus=corpus, references=["Patel (2022). A Paper."]) == 1
  assert json.loads(capsys.readouterr().out)["results"][0]["reason_code"] == "reference_ambiguous"


def test_main_flags_background_finding_trace(tmp_path, capsys):
  corpus = [{"key": "paper-one", "ids": {"pmcid": "p1"},
             "title": "A Paper", "authors": ["Priya Patel"], "year": 2022,
             "role": "background"}]
  synthesis = "Readmissions fell in the treatment arm (Patel, 2022)."
  entry = _entry(claim="Readmissions fell in the treatment arm.",
                 role="background")
  assert _run_main(tmp_path, [entry], synthesis=synthesis, corpus=corpus) == 1
  out = json.loads(capsys.readouterr().out)
  assert out["background"] == 1
  assert [result["reason_code"] for result in out["results"]
          if result["status"] == "uncovered_claim"] == [
      "coverage_background_finding"]


def test_coverage_detects_parenthetical_year_suffix():
  synthesis = ("Outcomes improved markedly overall (Smith, 2020a). "
               "A second distinct finding was reported (Lee et al., 2021b).")
  gaps = cc.coverage_gaps(synthesis, [], _trusted_results([]))
  assert len(gaps) == 2
  assert {gap["reason_code"] for gap in gaps} == {
      "coverage_identity_missing"}


def test_title_quote_on_fulltext_is_needs_review(tmp_path):
  ft = ("# A Controlled Study of Structured Exercise for Hospital "
        "Readmission in Adults\n\nWe enrolled 814 patients in the trial.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": ft}})
  r = cc.check_entry(_entry(
      claim="Exercise affects hospital readmission outcomes broadly.",
      quote="A Controlled Study of Structured Exercise for Hospital "
            "Readmission in Adults"), ws)
  assert r["quote_is_title"] is True
  assert r["status"] == "needs_review"


def test_bold_pdf_title_quote_is_needs_review(tmp_path):
  ft = ("**A Controlled Study of Structured Exercise for Hospital "
        "Readmission in Adults**\n\nWe enrolled 814 patients in the trial.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": ft}})
  r = cc.check_entry(_entry(
      claim="Exercise affects hospital readmission outcomes broadly.",
      quote="A Controlled Study of Structured Exercise for Hospital "
            "Readmission in Adults"), ws)
  assert r["quote_is_title"] is True
  assert r["status"] == "needs_review"


def test_multiline_bold_pdf_title_after_frontmatter_is_needs_review(tmp_path):
  ft = ("Downloaded from publisher.example\n\n"
        "**A Controlled Study of Structured Exercise for\n"
        "Hospital Readmission in Adults**\n\n"
        "We enrolled 814 patients in the trial.")
  ws = _ws(tmp_path, {"p1": {"fulltext.md": ft}})
  r = cc.check_entry(_entry(
      claim="Exercise affects hospital readmission outcomes broadly.",
      quote="A Controlled Study of Structured Exercise for Hospital "
            "Readmission in Adults"), ws)
  assert r["quote_is_title"] is True
  assert r["status"] == "needs_review"


def _num_sentence(num):
  return ("The measured outcome reached %s across the enrolled study cohort "
          "during the follow up observation window here today now" % num)


def _random_number(rng):
  kind = rng.choice(["int", "int", "decimal", "signed", "comma"])
  if kind == "int":
    return str(rng.randint(1, 999))
  if kind == "decimal":
    return "%d.%d" % (rng.randint(0, 99), rng.randint(1, 9))
  if kind == "signed":
    return "-%d" % rng.randint(1, 99)
  return "{:,}".format(rng.randint(1000, 9_999_999))


def _fabricate(num, rng):
  digits = [c for c in num if c.isdigit()]
  for _ in range(20):
    mut = rng.choice(["digit", "drop", "add", "sign", "dot"])
    if mut == "digit" and digits:
      i = rng.randrange(len(num))
      if num[i].isdigit():
        cand = num[:i] + str((int(num[i]) + rng.randint(1, 8)) % 10) + num[i + 1:]
      else:
        continue
    elif mut == "drop" and len(digits) > 1:
      i = next(j for j, c in enumerate(num) if c.isdigit())
      cand = num[:i] + num[i + 1:]
    elif mut == "add":
      cand = str(rng.randint(1, 9)) + num
    elif mut == "sign":
      cand = num[1:] if num.startswith("-") else "-" + num
    elif mut == "dot":
      cand = num + ".%d" % rng.randint(1, 9) if "." not in num else num.replace(".", "")
    else:
      continue
    if _norm(cand) != _norm(num) and any(c.isdigit() for c in cand):
      return cand
  return None


def _norm(tok):
  return tok.replace(",", "")


def test_fuzz_number_grounding():
  rng = __import__("random").Random(1234)
  verified_genuine = flagged_fabricated = 0
  for _ in range(2000):
    num = _random_number(rng)
    src = cc.normalize_text(_num_sentence(num))
    genuine = cc.normalize_text(_num_sentence(num))
    assert cc.find_quote(genuine, src)["method"] is not None, (
        "genuine rejected: %r" % num)
    verified_genuine += 1
    fab = _fabricate(num, rng)
    if fab is None:
      continue
    quote = cc.normalize_text(_num_sentence(fab))
    assert cc.find_quote(quote, src)["method"] is None, (
        "fabricated verified: source %r quote %r" % (num, fab))
    flagged_fabricated += 1
  assert verified_genuine == 2000
  assert flagged_fabricated > 1500


if __name__ == "__main__":
  sys.exit(pytest.main([__file__, "-v"]))


def test_unlisted_cited_papers_matches_references_by_doi_or_title():
  corpus = [
      {"key": "a", "ids": {"doi": "10.1/a"}, "title": "Amber Garden Recall"},
      {"key": "b", "ids": {}, "title": "Ivory Harbor Recall"},
      {"key": "c", "ids": {}, "title": "Cobalt Field Trial"},
  ]
  entries = [{"paper_id": "a"}, {"paper_id": "b"}, {"paper_id": "c"},
             {"paper_id": "c"}, {"paper_id": "unknown"}]
  references = [{"doi": "https://doi.org/10.1/A"},
                "Vale N. (2024). Ivory Harbor Recall. Invented Journal."]

  assert cc.unlisted_cited_papers(entries, corpus, references) == ["c"]


def test_unlisted_cited_papers_rejects_non_list_references():
  with pytest.raises(ValueError):
    cc.unlisted_cited_papers([], [], {"doi": "10.1/a"})


def test_unregistered_cited_papers_lacks_doi_pmid_pmcid_and_arxiv():
  corpus = [
      {"key": "a", "ids": {"doi": "10.1/a"}},
      {"key": "b", "ids": {"pmid": "1"}},
      {"key": "c", "ids": {"openalex": "W1", "doi": ""}},
      {"key": "e"},
      {"key": "f", "ids": {"arxiv": "1706.03762"}},
  ]
  entries = [{"paper_id": key} for key in "abccef"] + [
      {"paper_id": "unknown"}, "not-an-entry"]

  assert cc.unregistered_cited_papers(entries, corpus) == ["c", "e"]


@pytest.mark.parametrize("written", [
    "10.1/AB", "https://doi.org/10.1/ab", "http://dx.doi.org/10.1/ab",
    "doi:10.1/ab", " DOI: 10.1/ab ",
])
def test_doi_key_folds_the_ways_a_doi_is_written(written):
  assert cc.doi_key(written) == "10.1/ab"


def test_unconfirmed_doi_papers_needs_the_doi_in_the_confirmed_set():
  corpus = [
      {"key": "a", "ids": {"doi": "https://doi.org/10.1/A"}},
      {"key": "b", "ids": {"doi": "10.9/invented", "pmid": "1"}},
      {"key": "c", "ids": {"pmid": "2"}},
  ]
  entries = [{"paper_id": key} for key in "abc"]

  assert cc.unconfirmed_doi_papers(entries, corpus, {"10.1/a"}) == [
      ("b", "10.9/invented")]


def _lumen(key, title):
  return {"key": key, "ids": {}, "title": title, "authors": ["Mira Lumen"],
          "year": 2024, "role": "evidence"}


def _pair(key, coauthor):
  return {**_lumen(key, key), "authors": ["Mira Lumen", f"Ana {coauthor}"]}


@pytest.mark.parametrize(("citation", "records", "reason"), [
    ("Lumen, 2024", [_lumen("amber", "Amber"), _lumen("ivory", "Ivory")],
     "citation_ambiguous"),
    ("Lumen and Vale, 2024", [_pair("amber", "Vale"), _pair("ivory", "Reed")],
     None),
    ("Lumen et al., 2024", [_pair("amber", "Vale"), _pair("ivory", "Reed")],
     "citation_ambiguous"),
    ("Lumen, 2024a", [_lumen("amber", "Amber"), _lumen("ivory", "Ivory")],
     None),
    ("Lumen, 2024", [_lumen("amber", "Amber")], None),
    ("Lumen, 2024", [_lumen("amber", "Amber"),
                     {**_lumen("ivory", "Ivory"),
                      "screening": {"status": "excluded"}}], None),
])
def test_author_year_citation_must_name_one_corpus_paper(
    citation, records, reason):
  entry = {"claim": "x", "paper_id": "amber", "citation": citation}
  [result] = cc._validate_citation_bindings([entry], records, None)
  assert (result or {}).get("reason_code") == reason


def _library_record(**fields):
  record = {"key": "aministryreport", "ids": {"zotero": "I9"},
            "title": "A Ministry Report", "authors": ["Cy Reed"], "year": 2022,
            "found_via": "zotero", "screening": {"status": "included"}}
  record.update(fields)
  return record


@pytest.mark.parametrize("reference", [
    {"title": "A Ministry Report"},
    "A ministry report.",
])
def test_identifierless_library_reference_is_flagged_for_downgrade(reference):
  corpus = [_library_record()]
  assert cc.library_unregistered_references(
      [reference], corpus, {"aministryreport"}) == {0}


@pytest.mark.parametrize("reference, title", [
    ("Reed, C. (2022). A Ministry Report. Ministry of Health.",
     "A Ministry Report"),
    ("WHO. Guidelines for invented treatment Y. 2019.", "Guidelines"),
    ({"title": "Guidelines for invented treatment Y"}, "Guidelines"),
])
def test_downgrade_needs_the_reference_title_to_be_the_record_title(
    reference, title):
  corpus = [_library_record(title=title, key="r")]
  assert cc.library_unregistered_references(
      [reference], corpus, {"r"}) == set()


@pytest.mark.parametrize("record, dirs", [
    (_library_record(found_via="openalex"), {"aministryreport"}),
    (_library_record(ids={"doi": "10.1/x"}), {"aministryreport"}),
    (_library_record(), set()),
])
def test_downgrade_needs_library_no_identifier_and_user_pdf(record, dirs):
  assert cc.library_unregistered_references(
      [{"title": "A Ministry Report"}], [record], dirs) == set()
